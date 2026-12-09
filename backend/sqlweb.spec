# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec: сборка exe-сервера Sql-web-client (P10.5).
# Сборка: cd backend && pyinstaller sqlweb.spec
# В FROZEN-режиме сервер ищет docs/schema.sql и frontend-dist/ рядом с exe
# (см. app/core/config.py), их копирует .github/workflows/release.yml.

from PyInstaller.utils.hooks import collect_all, collect_submodules

datas = []
binaries = []
# uvicorn.run("app.main:app") импортирует приложение по имени - нужен явный
# hidden import; uvicorn/sqlalchemy/apscheduler грузят модули динамически
# (диалекты, циклы событий), поэтому собираются целиком
hiddenimports = ["app.main", "app.api", "app.db.adapters"]

for package in ("uvicorn", "sqlalchemy", "apscheduler", "passlib", "anyio"):
    pkg_datas, pkg_binaries, pkg_hidden = collect_all(package)
    datas += pkg_datas
    binaries += pkg_binaries
    hiddenimports += pkg_hidden

hiddenimports += collect_submodules("app")

a = Analysis(
    ["run.py"],
    pathex=["."],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="SqlWebClient",
    debug=False,
    upx=False,
    console=True,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="SqlWebClient",
)
