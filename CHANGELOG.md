# Changelog

Все заметные изменения проекта. Формат основан на Keep a Changelog.

## Unreleased

### Добавлено

- BLOB-поля таблиц: содержимое двоичных колонок не читается при загрузке
  таблиц, редактор одного поля по кнопке «Открыть» в ячейке (Этап 36,
  2026-12-16, ветка feat/blob-lazy-load-editor). Повод: таблицы с
  BLOB-полями (VARBINARY/BLOB/BYTEA) загружались недопустимо долго -
  страница строк читала все двоичные значения целиком, а в гриде эти
  данные оператору почти не нужны. Задача 1: SELECT страницы строк
  собирает NULL AS <blob> вместо BLOB-колонки (СУБД не читает данные
  вовсе), рядом служебный флаг (col IS NULL) AS __blob_isnull__col
  отличает NULL-поле от заполненного без чтения BLOB; в строках -
  заглушки __blob__/__blob_null__, список BLOB-колонок - в новом поле
  blob_columns ответа /rows; полнотекстовый поиск и CSV/XLSX-экспорт не
  трогают содержимое (<BLOB>), пакет /changes отклоняет заглушки. Задача
  2: кнопка «Открыть» в BLOB-колонке грида (нередактируемая) открывает
  модальный редактор BlobEditorDialog - представления BIN (hex-дамп),
  Текст UTF-8 (редактируемый), Рисунок (PNG/JPEG/GIF/WebP/BMP/ICO),
  Python-скрипт, Java-скрипт, PDF (iframe-просмотрщик), тип по умолчанию
  BIN с подсказкой по магическим числам; загрузка файла любого типа с
  компьютера, скачивание содержимого, запись base64 или NULL
  (POST /api/connections/{id}/blob и .../blob/write, одна ячейка - одна
  транзакция, роль editor для записи); лимит значения BLOB_MAX_BYTES
  (64 МБ по умолчанию, 413 blob_too_large). Тесты
  unit/test_blob_editor.py (9), документация docs/blob-editor.md, README,
  PLAN 7.22; dist пересобран. Версия приложения поднята до 1.2.6 (видна
  в `GET /api/health`). Релиз: тег v1.0.6 (Release workflow: docker GHCR
  + exe PyInstaller one-directory Windows x64 + GitHub Release с архивом
  SqlWebClient-1.0.6-windows-x64.zip).
- Сборка exe без IDE одной командой: build_exe.bat (PyInstaller) и
  build_nuitka.cmd (Nuitka standalone) в корне репозитория
  (2026-12-15, ветка feat/table-designer). Повод: рассинхрон окружений
  сборки - pyinstaller запускался из глобального Python на C:
  (`C:\...\Python312`), в то время как pip ставил пакеты в venv проекта
  на другом диске (`D:\Python\Client\Sql-web-client`): «Requirement
  already satisfied» относится к venv, а сборка падала с «пакет
  'apscheduler' не установлен в окружении сборки». Оба скрипта создают
  изолированный venv `.venv-build` в корне из найденного Python 3.11+
  (`py -3`, иначе `python`, с проверкой версии) и выполняют все вызовы
  pip/python только через `.venv-build\Scripts\python.exe` - PATH и
  активные venv на сборку больше не влияют, проектный venv и
  глобальный Python не затрагиваются. build_exe.bat: установка
  requirements.txt + pyinstaller + ibm_db, PyInstaller
  (backend/sqlweb.spec), копирование рядом с exe того же состава, что
  release.yml (docs/schema.sql, frontend-dist, config.ini.example,
  README.md, tools/), напоминание сделать git pull, если sqlweb.spec в
  локальной копии устарел (нет ensure_packages), режим clean;
  переводы строк CRLF (*.bat/*.cmd зафиксированы в .gitattributes).
  build_nuitka.cmd: тот же venv, Nuitka standalone с набором пакетов,
  зеркалящим sqlweb.spec (--assume-yes-for-downloads для авто-установки
  C-компилятора MinGW64, --lto=no для скорости первой сборки, условный
  --include-package=multipart), входная точка backend/nuitka_main.py -
  run.py + регистрация clidriver Db2 из каталога сборки (аналог runtime
  hook pyi_rth_ibm_db.py; sys.frozen выставляется явно при
  `__compiled__`, чтобы config.py резолвил config.ini/schema.sql/
  frontend-dist рядом с exe как в PyInstaller); clidriver копируется в
  dist из ibm_db в .venv-build. Результаты (.venv-build/,
  backend/dist-nuitka/) в .gitignore. Документация: docs/build-exe.md,
  раздел 1 и таблица частых ошибок (раздел 7).

- build.bat / build.cmd в корне репозитория (2026-12-15, ветка
  build/release-scripts): пошаговая локальная реплика релизной сборки
  GitHub (job «exe» в .github/workflows/release.yml; v1.0.0-v1.0.2
  собирались этим пайплайном). Те же шесть шагов: поиск Python 3.11+
  (`py -3.11` - как setup-python@v5 в CI; затем `py -3`, затем
  `python`), изолированный venv `.venv-build` (аналог свежего runner,
  переиспользуется; clean пересоздает), pip install -r
  backend/requirements.txt ibm_db pyinstaller, pyinstaller sqlweb.spec
  --noconfirm, копирование рядом с exe того же состава (docs/schema.sql,
  frontend/dist -> frontend-dist, backend/config.ini.example, README.md,
  backend/tools -> tools), Compress-Archive ->
  SqlWebClient-<версия>-windows-x64.zip в корне репозитория (в CI версия
  берется из пуш-тега v*, локально - первый аргумент скрипта или
  app_version из backend/app/core/config.py). build.cmd - обертка над
  build.bat: единая реализация, файлы не расходятся. Все вызовы
  pip/python - только через .venv-build\Scripts\python.exe; переводы
  строк CRLF (*.bat/*.cmd в .gitattributes), текст ASCII-only.
  Документация: docs/build-exe.md, раздел 1.

- Вкладка «QCC — настройки и спецификации» (2026-12-15, ветка
  feat/table-designer): просмотр файлов контроля качества кристаллов
  .qcc (базы Access, установки PK408) в форме таблицы настроек и
  спецификации. Настройки (таблица Setup, 1 строка × ~250 колонок) -
  вертикальная таблица «Параметр | Значение» с разделами: Основные,
  Паразитные резонансы (режимы 1-4, общие), ДЛД (общие, шаги 1-35);
  пустые значения QCC (|x| >= 1e30) - прочерк, логические колонки
  (-1/0) - Да/Нет, целые - без «.0». Спецификации (таблица Tests) -
  строка на тип измерения (FR/C1/Q/NSPUR/NSPRR/NSPFR/SPUR/SPRR/SPFR/RR,
  с расшифровкой кодов), русские подписи всех ~42 колонок (пределы,
  опорные значения, CL, режимы, формат вывода). Источники файла: путь
  на сервере (GET /api/qcc-viewer/view; обозреватель /api/files/browse
  в новом режиме qcc_files), загрузка с компьютера (POST
  /api/qcc-viewer/upload -> data/uploads/qcc, без создания подключения,
  лимиты общие с загрузкой Access) и подключение mdb с file_path на
  .qcc (GET /api/qcc-viewer/view-connection/{id}). Чтение - бэкендами
  mdb-адаптера (pyodbc/mdbtools/access-parser) без записи в БД
  подключений. Тесты: tests/unit/test_qcc_viewer.py (фикстура .qcc
  собирается MdbWriter/Jackcess), 14 тестов. Документация:
  docs/qcc-viewer.md.

### Исправлено

- регресс Этапа 36 в MySQL: таблицы с BLOB-полями TINYBLOB/MEDIUMBLOB/
  LONGBLOB по-прежнему грузились недопустимо долго, кнопка «Открыть»
  редактора BLOB не появлялась (2026-12-17, ветка
  fix/blob-mysql-type-detection). Причина: список двоичных типов
  _BINARY_TYPES в app/services/values.py проверял точное имя "blob" -
  MySQL-адаптер возвращает COLUMN_TYPE как есть, и tinyblob/mediumblob/
  longblob попадали в семейство text: SELECT страницы строк читал
  двоичное содержимое целиком (pymysql bytes -> json_safe -> hex,
  мегабайты на строку), blob_columns ответа /rows оставался пустым и
  грид не рисовал кнопки «Открыть». Исправление: tinyblob, mediumblob и
  longblob добавлены в _BINARY_TYPES, плюс защитное правило «исходное
  имя типа содержит blob» для произвольных объявленных типов SQLite
  ("long blob") и будущих СУБД (текстовых типов со словом blob не
  существует; longtext/mediumtext остаются текстом). Затронуты все
  потребители family_of: страница строк, полнотекстовый поиск,
  CSV/XLSX-экспорт, пакет /changes, точечные API blob/blob/write.
- критический баг редактора BLOB: «Сохранить в поле» портил содержимое
  (2026-12-17, ветка fix/blob-mysql-type-detection). BlobEditorDialog
  кодировал байты в base64 как btoa(String.fromCharCode(...chunked(...))):
  chunked() уже возвращает строку с кодами символов 0-255, спред
  раскладывал её на отдельные символы-аргументы, ToUint16 каждого
  не-числового символа давал 0 - в БД записывалась верная длина из
  нулевых байтов (любой ввод, включая «Загрузить файл…», превращался в
  00 00 00...). Исправление: btoa(chunked(currentBytes)) - повторным
  кодированием порции больше не оборачиваем. Проверено живым
  e2e-сценарием: текст «Тест порчи данных: héllo wörld 你好» (54 байта
  UTF-8, кириллица/диакритика/CJK) и PNG-файл сохраняются и читаются
  байт-в-байт.
- детект ICO в редакторе BLOB: условие head[1]===0x00 && head[1]===0x01
  не могло сработать (одна и та же переменная сравнивалась с двумя
  значениями); исправлено на сигнатуру ICO 00 00 01 00 (head[2]===0x01).
- регрессия v1.0.4: таблицы данных не открывались в режиме редактора -
  при выборе таблицы из дерева интерфейс выводил пустое окно
  (2026-12-16). Причина: в фиксе ID-колонок из сигнатуры
  buildColumnDefs (TableEditor.jsx) был удален третий параметр
  editable, а его использование в теле функции осталось (колонка
  селектора с чекбоксами, `if (editable && defs.length > 0)`) -
  ReferenceError: editable is not defined при первом рендере
  TableEditor, React снимал компонент, грид не строился. Vite-сборка
  такой код пропускает (синтаксис валиден), юнит-тесты backend
  фронтенд не покрывают - битый bundle index-SuIzTHbo.js попал в
  frontend/dist и в релиз v1.0.4. Исправление: параметр editable
  возвращен в сигнатуру и вызов (и в deps useMemo) - колонки
  первичного ключа («ID») остались редактируемыми, как задумано
  в v1.0.4, селектор строк работает. Профилактика: в проект добавлен
  ESLint (flat config, no-undef через eslint:recommended, плагин
  eslint-plugin-react-hooks: rules-of-hooks error, exhaustive-deps
  warn, no-unused-vars warn - легаси-шум не блокирует), скрипт
  npm run lint и отдельная задача «Фронтенд (ESLint + сборка)»
  в CI (setup-node 20, npm ci, npm run lint, npm run build);
  no-undef на регрессии v1.0.4 срабатывает (проверено на старом
  коде), новый bundle index-CmHAE1PI.js пересобран. Версия приложения
  поднята до 1.2.5 (видна в `GET /api/health`). Релиз: тег v1.0.5
  (Release workflow: docker GHCR + exe PyInstaller one-directory
  Windows x64 + GitHub Release с архивом
  SqlWebClient-1.0.5-windows-x64.zip).
- ruff check app tests падал в CI ветки (15 ошибок, 2026-12-16,
  накоплены до фикса ID-колонок, с ним не связаны): I001 -
  несортированные импорты (11 файлов), F811 - дубль функции
  filter_plan_tables в sync_database.py (удален старый экземпляр),
  B023 - замыкание переменной цикла file_id_families в
  measure_files.py (значение привязано параметром page_result),
  F841/UP035/B905 - прочие. black переформатировал 32 файла.
  Юнит-набор после правок: 746 passed, 1 skipped.
- колонки с «ID» в имени не редактировались в режиме таблицы
  (2026-12-16). Причина: грид (TableEditor.jsx, buildColumnDefs)
  помечал `editable: false` каждую колонку, входящую в первичный
  ключ, а в базах пользователя первичным ключом почти всегда
  оказывается колонка с «ID» в имени - править ее было нельзя,
  хотя сервер умеет применять такие изменения: строка ищется по
  исходным значениям ключа, новое значение уходит колонкой в
  `values` (UPDATE ... WHERE ID = <исходное>). Исправление: флаг
  editable больше не снимается с PK-колонок - редактирование
  регулируется только режимом грида (readOnly у DataGrid/defaultColDef,
  как для всех остальных колонок); подсказка заголовка PK-колонки
  обновлена («редактируется; сервер найдет строку по исходному
  значению»), убран спец-размер PK-колонок (maxWidth 180). Вставка
  не менялась: пустой PK по-прежнему не отправляется - СУБД
  подставит DEFAULT/IDENTITY. Тесты:
  tests/unit/test_table_changes.py::test_update_primary_key_column
  (изменение ключа id: 2 -> 20 через UPDATE по исходному ключу),
  полный юнит-набор 746 passed / 1 skipped. Версия приложения поднята
  до 1.2.4 (видна в `GET /api/health`) - по ней можно убедиться, что
  сервер перезапущен на исправленном коде. Релиз v1.0.4: гит-тег
  v1.0.4 запускает Release workflow (docker-образ GHCR + exe
  PyInstaller one-directory Windows x64 + GitHub Release с архивом
  SqlWebClient-1.0.4-windows-x64.zip).
- CI-сборка exe релиза v1.0.3 обрывалась после этапа Analysis
  (прогон 49565186687, 2026-12-15, job «exe (PyInstaller, Windows x64)»):
  в пост-проверке состава бандла (sqlweb.spec) кортежи a.binaries
  распаковывались как пары `for dest, _src in a.binaries`, а в
  PyInstaller 6 это тройки (dest, src, typecode) - ValueError: too many
  values to unpack (expected 2). Исправлено на индекс entry[0], как в
  проверке a.pure выше. Локальная Linux-валидация баг не поймала: блок
  обернут в if sys.platform.startswith("win") и на Linux не выполняется.
  docker-образ GHCR в том же прогоне собрался успешно, релиз не
  публиковался (задача release - skipped); тег v1.0.3 перезапускается
  после фикса.
- запуск exe падал при импорте cryptography: «ImportError: DLL load
  failed while importing _rust: Не найден указанный модуль»
  (2026-12-15, ветка feat/table-designer). Причина: `_rust.pyd`
  (cryptography 51, колесо cp311-abi3-win_amd64) и `_bcrypt.pyd`
  (bcrypt) собираются под стабильный ABI (PEP-384) и линкуются против
  `python3.dll` - тонкого форвардера к `python312.dll`; это не системная
  DLL, и если она не попала в бандл, LoadLibrary расширения падает
  именно с «DLL load failed». Сборка exe при этом проходит успешно,
  падение - при старте сервера до поднятия порта. Таблица импортов
  проверена на реальном колесе cryptography 51.0.1 (objdump): python3.dll,
  VCRUNTIME140.dll и системные bcrypt/CRYPT32/WS2_32/ADVAPI32/USER32/
  KERNEL32/ntdll/api-ms-win-crt-*; OpenSSL вшит статически (отдельных
  libssl/libcrypto в колесе нет). sqlweb.spec укладывает `python3.dll`,
  `vcruntime140.dll` и `vcruntime140_1.dll` в бандл явно из
  `sys.base_prefix` (ветка только для Windows; отсутствующий файл -
  предупреждение сборки) и после Analysis проверяет фактический состав
  `a.binaries`: нет `python3.dll`/`vcruntime140.dll` - сборка прерывается
  с понятным текстом вместо сломанного exe. Проверено полной сборкой и
  дым-тестом замороженного сервера (cryptography 51.0.1): GET /api/health,
  POST /api/auth/login (bcrypt+JWT), «Планировщик запущен».
- build(pyinstaller): сборка обрывалась ошибкой «пакет 'apscheduler' не
  установлен в окружении сборки», если pyinstaller запущен в venv/Python
  без runtime-зависимостей (2026-12-15, ветка feat/table-designer).
  sqlweb.spec теперь сначала сам доустанавливает отсутствующие пакеты
  через `sys.executable -m pip install` (pyinstaller исполняет spec тем
  же интерпретатором, которым запущен, поэтому установка попадает в то
  же окружение; уже установленные пакеты не трогаются - без --upgrade,
  имена модулей переводятся в имена пакетов PyPI: jwt -> PyJWT,
  pydantic_settings -> pydantic-settings, pymysql -> PyMySQL,
  access_parser -> access-parser). Ошибка сборки остается только если
  pip не удался (нет сети/доступа к PyPI). Опциональные пакеты
  доустанавливаются так же, ibm_db не доустанавливается намеренно
  (~84 МБ clidriver). Документация: docs/build-exe.md, раздел 2.
- лог: поток «ERROR access_parser: Error while parsing MSysObjects
  table chunk.» при открытии .mdb/.accdb воспринимался как поломка базы
  (2026-12-15, ветка feat/table-designer). Разбор исходников
  access-parser 0.0.6 показал: сообщение пишется в parse_lvprop() при
  неразобранном куске доп. метаданных LvProp (форматы колонок), который
  библиотека сама пропускает, - данные таблиц парсятся штатно; строка
  «INFO access_parser: DataBase version 0» означает Jet 3 (Access 97):
  VERSION_3 = 0x00, а не «версия не распознана». В app/core/logging.py
  добавлен AccessParserNoiseFilter (подключается в setup_logging к
  logger'у access_parser): первое вхождение некритичного сообщения
  понижается до WARNING с пояснением, повторы подавляются (каждый 25-й
  печатается со счетчиком), «DataBase version 0» снабжается
  расшифровкой «(Jet 3 / Access 97)»; прочие записи access_parser
  проходят без изменений. Тесты: tests/unit/test_logging_noise.py,
  7 тестов.

- build(pyinstaller): exe падал при запуске с `ModuleNotFoundError: No
  module named 'pydantic_settings'` (2026-12-15, ветка
  feat/table-designer, issue #79). Причина: сборка spec a401560
  полагалась только на статический анализ PyInstaller - если
  pydantic-settings не попадал в то же окружение, где работал
  PyInstaller (не установлен / другое окружение venv), анализ молча
  пропускал модуль (строчка `missing module named pydantic_settings -
  imported by app.core.config` лишь в warn-файле среди прочих
  предупреждений) и собирал сломанный exe. Исправление в sqlweb.spec:
  pydantic/pydantic_core/pydantic_settings собирются явно
  (collect_all), а после Analysis граф модулей a.pure сверяется с
  REQUIRED_PACKAGES - не хватает любого обязательного пакета, сборка
  прерывается с понятной ошибкой вместо сломанного exe. Проверено
  сборками: без пакета - сборка падает с текстом ошибки (rc=1);
  с пакетом - exe стартует, GET /api/health отвечает 200. Заодно в
  REQUIRED_PACKAGES добавлены пакеты стартовой цепочки, которые
  импортируются top-level, но не были перечислены (все подтверждены
  AST-сканом пакета app и падениями замороженного сервера):
  cryptography (app/core/security.py - Fernet, шифрование паролей
  подключений), pymysql (app/db/adapters/mysql.py, адаптеры грузятся
  при старте), dbf (app/db/adapters/dbf_adapter.py - без пакета exe
  падает на старте) и openpyxl (app/services/export.py - импортируется
  api/logs.py и api/queries.py при старте).

- build(pyinstaller): исправлена exe-сборка - предупреждения
  `collect_data_files/collect_dynamic_libs - skipping ... as it is not a
  package` для apscheduler/passlib/ibm_db и неработающий в бандле драйвер
  Db2 (2026-12-15, ветка feat/table-designer, issue #72). Диагностика:
  PyInstaller печатает это предупреждение в двух неразличимых случаях -
  (а) пакета НЕТ в окружении сборки, (б) пакет установлен как top-level
  модуль (не каталог-пакет); у apscheduler/passlib случай (а) означал,
  что exe не запустится вовсе (app/main.py импортирует планировщик и
  авторизацию при старте), а ibm_db - всегда случай (б): это top-level
  C-расширение (ibm_db.cpXXX-win_amd64.pyd + ibm_db_dbi.py), рядом с
  которым лежат каталоги clidriver/ (клиентские библиотеки Db2, ~84 МБ)
  и certs/, поэтому collect_all собирал только имя модуля, а clidriver
  не попадал в exe никогда; кроме того, путь clidriver/bin в обычном
  Python регистрирует _ibm_db_register_dll.py через .pth-файл
  ibm_db_dll.pth из комплекта ibm_db (>= 3.4), а в exe .pth-файлы не
  выполняются. Исправления в backend/sqlweb.spec: (1) проверка
  обязательных пакетов (fastapi, uvicorn, sqlalchemy, apscheduler,
  passlib, anyio, tzdata, pydantic, pydantic-settings, PyJWT) до
  начала анализа - при отсутствии сборка прерывается с понятной
  ошибкой «pip install -r requirements.txt» вместо молчаливого
  предупреждения и сломанного exe; (2) опциональные пакеты
  (pymssql, access_parser, psutil, websockets, httptools,
  python_multipart, ibm_db) при отсутствии дают явное предупреждение
  spec с указанием, какая функция будет недоступна; (3) clidriver/
  и certs/ собираются вручную из каталога пакета ibm_db, путь
  clidriver/bin в exe регистрирует новый runtime hook
  backend/pyi_rth_ibm_db.py (os.add_dll_directory + PATH, как в
  _ibm_db_register_dll.py из wheel); (4) добавлен hidden import
  ibm_db_otel - C-расширение импортирует его динамически через
  PyImport_ImportModule при ibm_db.connect, статический анализ это
  не видит (без него подключение к Db2 в exe падает с
  «No module named 'ibm_db_otel'» - обнаружено дым-тестом).
  Проверено полной сборкой в чистом окружении (Linux, Python 3.12,
  PyInstaller 6.22.3, полный requirements.txt + ibm_db 3.4):
  предупреждений «as it is not a package» - 0, clidriver (121 МБ)
  и certs в dist/SqlWebClient/_internal, дым-тест замороженного
  сервера - GET /api/health 200, POST /api/auth/login 200 (JWT),
  POST /api/connections/test к Db2 - драйверная ошибка
  SQL30082N от IBM CLI (клиентские библиотеки в бандле работают,
  ошибка сети/учетных данных, а не сборки), планировщик запущен.
  Документация: docs/build-exe.md (новое руководство: окружение,
  состав бандла, нормальные/ненормальные предупреждения, дым-тест,
  частые ошибки), README (вариант 3, таблица документации).
- Баг-фикс 3 задачи 22: кириллица в ссылках скачивания - UTF-8
  percent-кодирование (RFC 3986), а не cp1251 (2026-12-15, ветка
  feat/table-designer). Дефект из отчета: файлы без русских букв
  в имени скачивались, с русскими сервер приложений MES1 давал
  ошибку - ссылка кодировалась байтами cp1251 «как браузер на
  странице Main» (charset=Windows-1251):
  `http://MES1:8080/Archive/W5250_72706/26-6580_%EF%EE%F1%EB%E52.zip`,
  но UTF-8-серверы (Tomcat 8+ по умолчанию декодирует URI как UTF-8,
  браузеры из адресной строки шлют UTF-8) отвергают cp1251-байты
  как невалидную последовательность. Теперь: (1) `_quote_path_segment`
  и `build_download_url` кодируют кириллицу байтами UTF-8 по
  умолчанию (`26-6580_после2.zip` ->
  `26-6580_%D0%BF%D0%BE%D1%81%D0%BB%D0%B52.zip`), колонка «Ссылка»
  сразу кликабельна на современных серверах; (2) `download_archive_file`
  пробует варианты по очереди: UTF-8 (основная), затем cp1251
  (запас для старых серверов Main в Windows-1251) - HTTP-отказ
  или страница ошибки при HTTP 200 (ловится по zip-подписи PK -
  локальный заголовок `PK\x03\x04`, пустой архив `PK\x05\x06`,
  spanned `PK\x07\x08`) пробует следующий вариант, итоговый `url` -
  рабочая ссылка; (3) при отказе обеих попыток сообщение поясняет,
  что кириллица имени пробована в UTF-8 и Windows-1251 (константы
  `_URL_ENCODING_PRIMARY`/`_URL_ENCODING_FALLBACK`). Тесты: сценарий
  кириллицы переписан (UTF-8 с первой попытки на UTF-8-сервере +
  запасная cp1251 на эмуляторе старого сервера `_LegacyCp1251Handler`),
  ожидания кодирования перевернуты (17 сценариев в test_http_servers.py,
  полный набор 741 проходит). Документация: docs/http-servers.md
  (раздел 2: кодирование UTF-8, запас cp1251, подпись PK), PLAN 1.29
  P34.14.

- Баг-фикс задачи 22: папка архива в ссылках скачивания - `machines.Dir`,
  а не `machines.Name`; кодирование сегментов как на странице Main
  (Windows-1251), скобки без %28%29 (2026-12-15, ветка feat/table-designer).
  Дефект из отчета: ссылка строилась по имени установки из machines.Name
  с процент-кодированием скобок -
  `http://MES1:8080/Archive/W2200%2872739%29/141226-2ch1.zip`, а сервер
  отвечал отказом; файлы лежат в папке `machines.Dir` (в Main
  `programs.updateServerDir` подменяет директорию файлов машины ее
  `Dir` -> `ServerFileDirectory` -> `folderServer` в `CompressFile` ->
  `Path = //Archive//<Dir>`), а Name (GetMachineByID) - только подпись
  в колонке «Установка»: `Name = «W2200(72739)»`, `Dir = «W2200»` ->
  `http://MES1:8080/Archive/W2200/141226-2ch1.zip`. Исправления в
  `build_download_url`/_machine_folder/_load_machine_info
  (services/http_servers.py): (1) без Path папка - `machines.Dir` по
  числовому Machine (запас - Name для баз без Dir, затем нечисловое
  Machine); `machine_name` больше не параметр ссылки - колонка
  «Установка» остается Name, POST /download убрал поле machine_name из
  payload и фронтенда; (2) кодирование сегментов - как браузер на
  странице Main (`charset=Windows-1251`): кириллица байтами cp1251
  (`26-6548_послб1.zip` -> `26-6548_%EF%EE%F1%EB%E11.zip`), символы
  вне cp1251 - UTF-8, ASCII sub-delims (скобки, дефисы) не кодируются
  вовсе; (3) при HTTP-отказе сервера «Скачать и подключить» повторяет
  запрос один раз с UTF-8 кодировкой (Tomcat 8 по умолчанию декодирует
  URI как UTF-8), итоговый `url` - рабочая ссылка. Тесты: 3 новых
  сценария (17 всего): Dir важнее Name (W2200(72739) -> W2200,
  cp1251-кодирование кириллицы и скобок), GET /files с machines.Dir +
  кириллическим именем, живое скачивание с запасной UTF-8 попыткой
  (cp1251 -> 404 -> UTF-8). Документация: docs/http-servers.md (раздел
  2: папка из Dir, кодирование cp1251), PLAN 1.27 P34.12; dist пересобран.

### Добавлено

- Колонка «Ссылка» и нормализация Path в ссылках файлов с HTTP-сервера -
  ссылки как в Main/ArchiveFiles.jsp (2026-12-15, ветка feat/table-designer).
  В ArchiveFiles.jsp ссылка на файл строится как NPK2ServerConstants.FTP_PATH +
  Path + "/" + Name (колонка «Ссылка», `<a href=...>Скачать</a>`), где роль
  FTP_PATH играет адрес сервера приложений, а Path пишется в БД двойными
  слэшами - CompressFile.WriteToArchiveTable сохраняет
  «//Archive//<сервер>» (например //Archive//Saunders1). Теперь: (1) во
  вкладке «Файлы с HTTP-сервера» добавлена колонка «Ссылка» - прямая
  кликабельная ссылка <base_url>/<Path>/<Name> (HttpFiles.jsx, открывается
  в новой вкладке, полный адрес виден и копируется, без выбранного сервера -
  прочерк), например http://mes1:8080 + //Archive//Saunders1 +
  261225_L.zip -> http://mes1:8080/Archive/Saunders1/261225_L.zip;
  (2) build_download_url (services/http_servers.py) нормализует Path:
  обратные слэши (\Archive\<сервер>) приводятся к прямым, как их трактует
  браузер в ссылках Main, пустые сегменты и лишние слэши убираются и раньше;
  значение Path в БД и в ответе GET /files не меняется, «Скачать и
  подключить» использует ту же ссылку. Тесты: test_http_servers.py - 2
  новых сценария (11 всего): build_download_url в стиле Main (Path
  «//Archive//Saunders1» и с обратными слэшами -> ссылка вида
  http://mes1:8080/Archive/Saunders1/261225_L.zip, кодирование пробелов и
  кириллицы) и сквозной сценарий GET /files + /download на живом HTTP-сервере
  с данными Main-стиля (download_url и url скачивания -
  <base>/Archive/Saunders1/261225_L.zip). Документация: docs/http-servers.md
  (раздел 2: колонка «Ссылка», нормализация Path), PLAN 1.26 P34.11; dist
  пересобран.

- Серверы приложений (HTTP) и вкладка «Файлы с HTTP-сервера»: скачивание
  zip-архивов файлов измерений, распаковка и подключение как источников
  данных (задача 17, 2026-12-15, ветка feat/table-designer). Переносит
  файловый архив НПК-2 (Main/ArchiveFiles.jsp) в веб-клиент: карточка
  «Серверы приложений (HTTP)» на странице «Настройки» - адрес сервера
  (префикс ссылок на файлы), опциональный Bearer-токен (шифруется Fernet,
  не возвращается API), таймаут и «Проверить доступность» (любой
  HTTP-ответ = доступность, как проверка сервера чата из задачи 9);
  хранение - новая таблица http_servers служебной БД (schema.sql).
  Вкладка «Файлы с HTTP-сервера» (/http-files): список файлов читается из
  таблицы Files выбранной БД (колонки подбираются по факту: ID/File_ID,
  Name/FileName, dater/Date, Size, Machine/Machine_Type, Path, Archive -
  как ArchiveData.getTable) с поиском, сортировкой (№/Название/Дата/
  Установка/Размер, как select «Сортировка» ArchiveFiles.jsp) и пагинацией;
  ссылка на файл строится как <base_url>/<Path>/<Name> (в Main -
  NPK2ServerConstants.FTP_PATH + Path + "/" + Name), сегменты кодируются
  quote(). Кнопка «Скачать и подключить»: скачивание zip с лимитами как у
  загрузки .mdb (http_download_max_mb, http_download_min_free_space_mb,
  атомарная запись .tmp_* в downloads_dir), безопасная распаковка
  (zip-slip - пути не выходят за каталог распаковки; zip-бомба - лимит
  http_extract_max_mb и 2000 записей) и авто-регистрация распакованных
  файлов как подключений только на чтение (.db/.sqlite/.sqlite3/.db3 -
  SQLite, .dbf/.mdt - DBF cp866, .mdb/.accdb/.qcc/.run - Access) с
  авто-именами и маркером original_filename: файл удаляется вместе с
  подключением (downloads_dir добавлен к upload_dir в
  _uploaded_connection_file, Этап 17). Проверка «есть ли этот файл в
  выбранной БД»: кнопка «Проверить в БД» по строке списка и автоматическая
  проверка при скачивании (поле db_check) - поиск по имени и File_ID в
  журнале saunders и таблице files выбранной БД, отсутствующие таблицы
  пропускаются. REST API /api/http-servers: CRUD и /test (admin),
  GET /files, POST /check-file (viewer, видимость подключения по min_role),
  POST /{id}/download (editor, как загрузка .mdb); операции в operation_log
  (http_server_*, http_file_check, http_file_download), ошибки в error_log.
  Настройки config.ini [files]: downloads_dir, http_download_max_mb (200),
  http_download_min_free_space_mb (100), http_extract_max_mb (1024).
  Фронтенд: HttpServersPanel.jsx (карточка настроек), страница
  HttpFiles.jsx (выбор сервера/БД/схемы, таблица файлов с бейджами «в
  БД»/«нет», итог скачивания со списком подключений и db_check),
  api/httpServers.js, маршрут /http-files, вкладка сайдбара «Файлы с
  HTTP-сервера»; пересборка frontend/dist. Тесты
  tests/unit/test_http_servers.py - 7 сценариев (CRUD с проверкой адреса и
  маскировкой токена, доступность на живом HTTP-сервере, список файлов с
  download_url и поиском, проверка в БД по имени и File_ID, скачивание с
  распаковкой и подключением + удаление файла с подключением, zip-slip,
  не-zip и отсутствующий на сервере файл); полный юнит-набор проходит.
  Документация: docs/http-servers.md, user-guide 6.8.
- Вкладка «Архив ПСИ | Протоколы»: перенос выбранных протоколов
  psidata/psidatatemp в архив (задача 15, 2026-12-14, ветка
  feat/psi-archive). Пресет services/psi_archive.py на универсальном
  движке row_archive.py (Этап 32) задает пары psidata ->
  psidata_archive и psidatatemp -> psidatatemp_archive: протокол =
  строка psidata + связанные строки psidatatemp, обе таблицы
  архивируются одновременно по одному ключу, в архив идут ТОЛЬКО
  выбранные протоколы (row_ids), авто-отбора по возрасту нет. Ключ
  протокола разрешуется автоматически: явная key_column; единственный
  первичный ключ psidata, если он не счетчик ID/RecordID; общий
  естественный ключ обеих таблиц (ProtNum/ProtocolNum/Protocol/Number/
  Num/File_ID - колонка, существующая и в psidata, и в psidatatemp);
  иначе PK/ID (для связанной пары рекомендуется задать key_column явно).
  Возврат из архива - обратное перемещение выбранных протоколов;
  предпросмотр показывает карточки протоколов исходной таблицы
  направления. Безопасность как в file_archive: один протокол - одна
  транзакция (сбой откатывает только его, прогон продолжает остальные;
  stop_on_error прерывает), параметры значений, экранирование
  идентификаторов по диалекту, отказ для read_only и ролей ниже editor,
  auto_create недостающих архивных таблиц по образцу основных (MySQL -
  CREATE TABLE LIKE, SQLite/MSSQL - копия без ключей), dry_run - отчет
  по строкам каждой таблицы, таблицы пары без колонки-ключа или без
  строк протокола пропускаются. Журналирование обязательное:
  operation_log (psi_archive_archive/psi_archive_restore с таблицами,
  ключом, row_ids и сводкой), error_log для каждого упавшего протокола +
  Rocket.Chat (категория psi_archive). REST API
  /api/psi-archive/{id}/preview|archive|restore. Фронтенд: страница
  PsiArchive.jsx (подключение/база, редактируемые имена четырех таблиц
  и ключа, направление, предпросмотр с галочками и «выбрать все»,
  пробный прогон, итоги по протоколам), api/psiArchive.js, маршрут
  /psi-archive, вкладка сайдбара; пересборка frontend/dist. Тесты
  tests/unit/test_psi_archive.py - 11 сценариев (предпросмотр с
  авто-ключом ProtNum, перенос обеих таблиц по ключу, протокол без
  строк temp, dry_run, возврат, таблица без ключа пропускается,
  auto_create обеих таблиц, отсутствие приемников с откатом и error_log,
  read_only, пустой архив, пользовательские имена таблиц). Документация
  docs/psi-archive.md, раздел 6.7 в docs/user-guide.md, Этап 33 в
  PLAN.md.

- Вкладка «Архив спецификаций»: перенос выбранных спецификаций в архив
  (задача 14, 2026-12-14). Новый универсальный движок
  services/row_archive.py переносит строки таблицы в архивную по образцу
  Transat_Archive.FUNC_DATA.add_to_Archie (INSERT ... SELECT + DELETE по
  ключу, колонка-счетчик ID/RecordID приемника не переносится - архив
  назначает свои значения), но в архив идут ТОЛЬКО выбранные строки
  (row_ids): авто-отбора по возрасту и keep_last нет, реестра с флагом
  Archive нет - таблица сама себе реестр. Пресет
  services/spec_archive.py задает пару specification ->
  specification_archive (имена переопределяются запросом tables, ключ -
  автоопределение: единственный первичный ключ или ID, иначе явная
  key_column вроде SpecID). Возврат из архива - обратное перемещение
  выбранных строк; предпросмотр показывает карточки строк (ключ + до 5
  колонок-меток Name/Date/Version/...) исходной таблицы направления.
  Безопасность: одна строка - одна транзакция (сбой откатывает только её,
  прогон продолжает остальные; stop_on_error прерывает), параметры
  значений, экранирование идентификаторов по диалекту, отказ для
  read_only и ролей ниже editor, auto_create недостающего приемника по
  образцу источника (MySQL - CREATE TABLE LIKE, SQLite/MSSQL - копия без
  ключей), dry_run - отчет по строкам каждой таблицы без изменений,
  таблицы без колонки-ключа или без строк пропускаются. Журналирование
  обязательное: operation_log (spec_archive_archive/spec_archive_restore
  с таблицами, ключом, row_ids и сводкой), error_log для каждой упавшей
  строки + Rocket.Chat (категория spec_archive). REST API
  /api/spec-archive/{id}/preview|archive|restore. Фронтенд: страница
  SpecArchive.jsx (подключение/база, редактируемые имена таблиц и ключа,
  направление, предпросмотр с галочками и «выбрать все», пробный прогон,
  итоги по строкам), api/specArchive.js, маршрут /spec-archive, вкладка
  сайдбара; пересборка frontend/dist. Тесты tests/unit/test_spec_archive.py
  - 13 сценариев (предпросмотр с авто-ключом, возврат из архива, пустой
  архив, перенос только выбранных, dry_run, возврат, auto_create,
  отсутствие приемника с откатом и error_log, read_only, пустой выбор,
  неверный ключ, отсутствие основной таблицы, пользовательские имена).
  Документация docs/spec-archive.md, раздел 6.6 в docs/user-guide.md,
  Этап 32 в PLAN.md.

- Вкладка «Архив файлов»: отправка файлов установок в архив и возврат
  обратно по образцу Transat_Archive (2026-12-14). Новый сервис
  services/file_archive.py переносит строки данных файла из основных таблиц
  в `<таблица>_archive` (INSERT SELECT по File_ID без колонки-счетчика
  ID/RecordID, как drop_str в FUNC_DATA.add_to_Archie), удаляет их из
  основных и ставит флаг Archive = 1 в журнале saunders и метаданных files
  (Move_To_Archive.py + Set_FIles_Archive_Attribute.py); возврат из архива
  выполняет обратное перемещение и сбрасывает флаг. Saunders (W2200)
  переносит все таблицы файла (crystal data, configuration, setup data,
  setup file headers, temperature table, post process data), Transat -
  transat и таблицы драйвера TTS100, ТЧХ2200 - только флаг (одна таблица);
  пары дедуплицируются по каноническим именам для БД без учета регистра.
  Параметры отбора: старше N месяцев (older_than_months, граница считается
  на сервере), оставить N свежих файлов установки (keep_last, как «-500» в
  Move_To_Archive.py), фильтры установки/типа, явный список File_ID.
  Безопасность: один файл - одна транзакция (сбой откатывает только его,
  прогон продолжает остальные; stop_on_error прерывает), параметры
  значений, экранирование идентификаторов по диалекту, отказ для read_only
  и ролей ниже editor, auto_create недостающих таблиц-приемников (MySQL -
  CREATE TABLE LIKE, SQLite/MSSQL - копия без ключей), пары без строк файла
  пропускаются. Журналирование обязательное: operation_log
  (file_archive_archive/file_archive_restore с параметрами и сводкой),
  error_log для каждого упавшего файла + Rocket.Chat (категория
  file_archive), сводка заданий в job_runs. REST API
  /api/file-archive/{id}/preview|archive|restore (dry_run - отчет без
  изменений). Автоматизация: новый тип задания file_archive
  (FILE_ARCHIVE_PAYLOAD_KEYS, валидация в jobs.py требует
  older_than_months или keep_last и табличное подключение; выполнение в
  job_runner.py, миграция CHECK в init_db.py и docs/schema.sql).
  Фронтенд: страница FileArchive.jsx (направление, параметры, предпросмотр
  с галочками, итоги по файлам, карточка автоматизации), api/fileArchive.js,
  маршрут /file-archive, вкладка сайдбара, тип задания в Jobs.jsx;
  пересборка frontend/dist. Тесты tests/unit/test_file_archive.py - 10
  сценариев (предпросмотр, архив с переносом строк и флагами, возврат,
  ошибка файла с продолжением и error_log, auto_create, read_only,
  задание с прогоном и валидацией). Документация docs/file-archive.md,
  разделы 6.5 и 7 в docs/user-guide.md.

- Выбор таблиц для синхронизации баз целиком (задача 21, 2026-12-14).
  Панель «Синхронизация баз целиком» (P6.15) получила выпадающий список
  «Какие таблицы синхронизировать» с тремя режимами: «Все таблицы» (all -
  прежнее поведение), «Выбранные таблицы» (selected - только отмеченные
  галочками в плане) и «Кроме заблокированных» (except_blocked - все таблицы,
  кроме заблокированных, то есть таблиц с замечаниями issues: нет общих
  колонок источник -> приемник, не удалось прочитать структуру и т.п.; такие
  таблицы и так пропускаются при создании задач). Каждая строка плана имеет
  галочку выбора, в заголовке - «выбрать все», быстрые кнопки «все»,
  «только без замечаний», «снять выделение» и счетчик «Выбрано: N из M»;
  отметка галочкой автоматически переключает режим на «выбранные».
  Заблокированные таблицы выделяются красной строкой и бейджем
  «заблокирована». REST API: POST /api/sync/database/plan и
  /api/sync/database/apply принимают блок table_selection
  {mode, tables} (имена без учета регистра, до 500 штук) и возвращают
  нормализованный table_selection и excluded_tables; ошибки
  table_selection_empty, table_selection_unknown_tables,
  invalid_table_selection_mode. В режиме selected заблокированная таблица
  не исключается молча - попадает в tasks_skipped с замечаниями. В режиме
  «выбранные» без отметок «Сравнить базы» показывает полный список для
  выбора, «Пробный прогон» и «Применить» заблокированы. Действие журнала
  sync_database_apply пишет table_selection и excluded_tables.
  Тесты tests/unit/test_sync_database.py - 11 новых сценариев (план и
  применение в режимах selected/except_blocked, регистронезависимость,
  dry_run, ошибки выбора, валидация pydantic) и API-тест
  test_database_plan_and_apply_with_table_selection в
  tests/unit/test_sync_api.py; юнит-набор 669 passed, 1 skipped.
  Документация docs/user-guide.md (раздел «Синхронизация баз целиком
  и выбор таблиц»), README.md.

- Дополнение задачи 18 - очистка и удаление таблицы на вкладке «Создание
  таблиц» (2026-12-14). В режиме «Изменить существующую» появился блок
  «Обслуживание таблицы»: «Очистить таблицу (TRUNCATE)» удаляет все строки
  с сохранением структуры (MySQL/MSSQL - нативный TRUNCATE TABLE, остальные
  СУБД - DELETE FROM; флажок «Использовать DELETE FROM вместо TRUNCATE» для
  MSSQL-таблиц с внешними ключами, где TRUNCATE запрещен), «Удалить таблицу
  (DROP)» убирает таблицу целиком; оба действия подтверждаются в модальных
  окнах с предпросмотром оператора, для удаления - вводом имени таблицы.
  Новый сервис services/table_maintenance.py: проверка таблицы по метаданным
  (table_not_found), сборка оператора под диалект (TRUNCATE/DELETE/DROP),
  выполнение одной транзакцией, dry_run, отказ для подключений «только
  чтение» (read_only_violation), запрет DROP в DBF-зеркале
  (drop_not_supported). REST API: POST /connections/{id}/truncate-table
  (ответ - оператор, число удаленных строк до выполнения, признак
  used_truncate) и POST /connections/{id}/drop-table (роль editor для обоих,
  действия журнала table_truncate/table_drop). Фронтенд: truncateTable/
  dropTable в api/tableDesigner.js, блок обслуживания, диалоги подтверждения
  и алерты результата в CreateTable.jsx; после удаления редактор сбрасывается,
  список таблиц обновляется. Тесты tests/unit/test_table_maintenance.py
  (16 сценариев: очистка с подсчетом строк, dry_run, use_delete, DROP,
  отказы, диалекты). Документация docs/table-designer.md (раздел 1.5).

- Этап 29 - изменение структуры существующих таблиц на вкладке «Создание
  таблиц» + SQL-скрипт создания таблицы (2026-12-14). Режим «Изменить
  существующую»: выбранная таблица загружается в визуальный редактор колонок
  (типы переводятся обратно в типы редактора, PK/NULL/DEFAULT/уникальность и
  автоинкремент восстанавливаются из метаданных и DDL); сервер сравнивает
  целевую структуру с текущей и строит минимальный набор ALTER-операторов под
  диалект выбранной СУБД: добавление/удаление колонок, изменение типа и
  NULL/DEFAULT (MySQL MODIFY COLUMN, MSSQL ALTER COLUMN, Db2 ALTER COLUMN SET
  DATA TYPE), переименование таблицы (RENAME TO / sp_rename) - операторы
  выполняются одной транзакцией, dry_run=true возвращает их без выполнения.
  Проверки до отправки в СУБД: удаление/добавление флага PK у существующей
  колонки, удаление PK-колонки, автоинкремент в существующую таблицу,
  NOT NULL без DEFAULT при добавлении, смена типа колонки в SQLite (нет
  ALTER) - понятные ошибки alter_not_supported; таблица без первичного
  ключа редактируется без требования PK. Новый сервис
  services/alter_table.py и REST API POST /connections/{id}/alter-table
  (роль editor, действие журнала table_alter). Предпросмотр DDL без
  выполнения: POST /connections/{id}/ddl-preview (валидация + сборка CREATE
  TABLE, доступен viewer, действие table_ddl_preview). SQL-скрипт текущей
  или проектируемой таблицы: кнопки «В буфер» (navigator.clipboard с
  запасными вариантами - execCommand, выделение текста для Ctrl+C) и
  «Скачать .sql» (текстовый файл <таблица>_create.sql). validate_columns
  получил require_primary_key=false для таблиц без ключа. Фронтенд:
  api/tableDesigner.js (alterTable, previewCreateDdl, fetchTableStructure,
  baseTypeFromSqlType, copyTextToClipboard, downloadTextFile), страницы
  CreateTable.jsx в двух режимах. Тесты tests/unit/test_alter_table.py
  (13 сценариев). Документация docs/table-designer.md.

- Этап 30 - запись структуры выбранных таблиц (с данными или без) в таблицу
  БД (2026-12-14). Кнопка «Записать в БД» на странице «Таблицы» открывает
  диалог: структура открытых таблиц (DDL как на вкладке структуры) и при
  включенном «с данными» строки источника (INSERT-операторы диалекта
  источника, лимит 50 000 строк) записываются в таблицу-архив вида
  sql_db_tables (ID автоинкрементный PK, Name VARCHAR(100), Create - DDL,
  Data - INSERT-операторы). Источники и приёмник - разные подключения и БД:
  каждая строка диалога берется из своей мульти-вкладки. Режимы записи:
  «заменить» (удалить строки с тем же Name перед вставкой) и «добавить»;
  автосоздание таблицы-приёмника при отсутствии (галочка «создать таблицу,
  если её нет»); несовместимая структура приёмника - понятная ошибка
  invalid_archive_table (колонки Name/Create/Data экранируются -
  зарезервированные слова, например SQLite). Новый сервис
  services/table_archive.py (collect_archived_table + write_archive,
  запись одной транзакцией приёмника через параметры) и REST API
  POST /api/table-archive/save (роль editor, видимость каждого подключения
  проверяется, действие журнала table_archive_write). Фронтенд:
  api/tableArchive.js, компонент TableArchiveDialog.jsx. Тесты
  tests/unit/test_table_archive.py (7 сценариев).

- Этап 31 - мульти-вкладки таблиц с сохранением состояния редактора
  (2026-12-14). Вкладка «Таблицы» показывает открытые таблицы мини-вкладками:
  выбор таблицы в дереве открывает её вкладкой, можно держать открытыми
  несколько таблиц одновременно - в том числе из разных подключений и баз
  (бейдж подключения на вкладке); открытые таблицы помечаются синей точкой в
  дереве; переключение вкладок ничего не перезагружает (все редакторы
  смонтированы, неактивные скрыты через display:none); «✕» закрывает вкладку,
  «Закрыть все» - все. При уходе со страницы (SPA-навигация) состояние
  каждого редактора - фильтры, сортировка, поиск, загруженные страницы строк,
  несохраненные правки - сохраняется в провайдере TableSelectionProvider и
  восстанавливается при возврате в той же сессии без перезагрузки с сервера.
  Фронтенд: state/table-selection.jsx (tabs/activeKey/snapshots),
  components/TableEditor.jsx (редактор одной таблицы со снапшотами),
  pages/Tables.jsx (панель вкладок), ConnectionTree.jsx (открытие вкладками,
  маркеры открытых таблиц), tree.css (.open-dot).

- Этап 28 - конвертация форматов файлов: открыть один файл и преобразовать
  его в другой формат + сохранить файл любой установки из БД в желаемом
  формате (2026-12-13). Паттерн взят из обработки Temperature_Measure
  (DashBoard_New): при обработке данные файла любой установки приводятся к
  единому представлению таблиц и сохраняются в нужном формате - здесь то же
  преобразование делает сервер между самими файлами. Новый сервис
  services/file_convert.py и REST API /api/file-convert (POST - multipart-
  загрузка файла и целевой формат, GET /formats - каталог форматов и
  готовность MDB-писателя): вход - .dbf/.mdt (библиотека dbf, кодировки
  cp866/cp1251, чтение как в адаптере Этапа 4 - только неудаленные записи,
  текст без хвостовых пробелов, даты ISO), .mdb/.accdb/.qcc/.run
  (access-parser, как Этап 16), .db/.sqlite (sqlite3, пользовательские
  таблицы), .csv (UTF-8/BOM либо cp1251, разделитель определяется
  автоматически), .xlsx (лист = таблица), .json (формат конвертера
  {"tables": [...]} либо список записей [{...}]); выход - csv/xlsx/json/
  sqlite(.db)/dbf/mdt/mdb (запись нативных форматов переиспользует
  native_export.py: DBF/MDT cp1251, MDB - Jackcess/JRE, SQLite - sqlite3;
  CSV/XLSX - export.py). Промежуточное представление - ConvertTable (имя,
  колонки, строки): многостраничные источники (листы XLSX, таблицы Access/
  SQLite, ключи JSON) переносятся целиком, DBF/MDT - однофайловые
  (однотабличные) форматы - записывается основная (первая) таблица данных;
  типы колонок выводятся по данным (integer/float/boolean/date/datetime/
  text). Новая страница «Конвертер файлов» (/file-convert, меню) - выбор
  файла (drag&drop), кодировка DBF/MDT, целевой формат, результат
  скачивается с именем источника и новым расширением (kh7700.dbf ->
  kh7700.xlsx); предупреждение, когда JRE недоступен и .mdb не собрать.
  Экспорт из БД в желаемом формате (второй сценарий): export_file_native
  принимает format=dbf/mdt/mdb/sqlite/csv/xlsx/json для файла ЛЮБОЙ
  установки - не только native (формат своей установки: KH7700 -> .dbf,
  TTS-100/CNA-300 -> .mdt, W2200/Saunders -> .mdb, ТЧХ2200 -> .db);
  выборка строк прежняя - строго по File_ID (для ТЧХ2200 дополнительно по
  msk_name/RunId), служебные поля записи в БД отбрасываются; MDB/SQLite -
  все таблицы файла, DBF/MDT - основная таблица данных (у ТЧХ2200 -
  Measurement, у Saunders - Crystal Data), JSON - формат конвертера файлов
  (читается обратно). Формат списка «Формат» на вкладке «Файлы измерений»
  расширен (csv/xlsx/dbf/mdt/mdb/sqlite/json), имя результата - имя файла
  журнала с расширением формата (MSK_204.db -> MSK_204.xlsx). Документация:
  docs/file-conversion.md (форматы, правила переноса таблиц, API,
  ограничения), README (возможности + таблица документации), PLAN 1.19.
  Тесты: unit/test_file_convert.py (24 теста: определение формата, CSV во
  все форматы с сохранением значений и кириллицы, DBF/MDT обеих кодировок,
  многостраничные источники SQLite/XLSX/JSON, запись .mdb и чтение обратно,
  API formats/convert/ошибки) и блок «Этап 28» в
  unit/test_measure_files_native.py (ТЧХ2200 -> json/xlsx/dbf, TTS-100 ->
  dbf, W2200 -> sqlite, неизвестный тип, неизвестный формат). Полный
  прогон: 621 тест, 0 падений.

- Подготовка sqlweb.spec (PyInstaller) к exe-сборке ветки feat/table-designer
  (2026-12-15). Спецификация фиксирует явно лениво импортируемые модули,
  которые статический анализ PyInstaller может пропустить: pymssql (драйвер
  MSSQL по умолчанию, Этап 22), access_parser (чтение .mdb/.accdb, Этап
  16), psutil (монитор ресурсов, Этап 12), websockets/httptools
  (uvicorn[standard]: транспорт WebSocket /api/ws и HTTP-парсер),
  python_multipart + прежний алиас multipart (starlette: разбор
  multipart-форм - загрузка .mdb/.dbf/файлов измерений). Условный
  collect_all добавлен для tzdata (база часовых поясов zoneinfo: на Windows
  системной базы нет, и планировщик без tzdata внутри exe падает с
  ZoneInfoNotFoundError) и ibm_db/ibm_db_dbi с клиентскими библиотеками
  clidriver (Db2, ставится только для Windows-релиза release.yml; при
  отсутствии пакета - no-op с предупреждением). tzdata перенесен из
  транзитивных зависимостей (APScheduler -> tzlocal -> tzdata только на
  Windows) в requirements.txt - сборка exe больше не зависит от случайного
  набора установленных пакетов. README: исправлена команда ручной сборки
  exe (pyodbc удален - драйвером MSSQL по умолчанию стал pymssql, Этап 22)
  и описан состав бандла. Спецификация проверена полной сборкой и
  дым-тестом замороженного сервера (Linux): GET /api/health, POST
  /api/auth/login (JWT), multipart-загрузка .mdb в /api/file-convert с
  конвертацией в CSV (python_multipart + access_parser), GET
  /api/http-servers (задача 17), psutil=True в мониторе ресурсов; в
  warn-файле нет критичных missing module.


### Исправлено

- Задача 22 - ссылки на скачивание файлов с HTTP-сервера указывали не
  на те файлы: на сервер уходила ссылка вида `http://MES1:8080/
  151226ch2.mdb`, а должна `http://mes1:8080/Archive/Saunders2/
  151226ch2.zip` (баг-фикс задачи 17, 2026-12-15). Проверен эталон
  Main (ветка mail_server_integration): файлы хранятся на сервере
  приложений в zip-архивах - CompressFile.addMask упаковывает файлы по
  маске имени (Files.getMask - имя до первой точки) в `<маска>.zip`, а
  ссылка в ArchiveFiles.jsp строится как server_dyr (WEB_FILES_ARCHIVE)
  + Path + "/" + Name, где таблица archive_files хранит
  Name=`<маска>.zip` и Path=`//Archive//<сервер>` (папка - ServerFileDirectory
  программы, Saunders2), тогда как таблица files хранит исходное имя
  (`151226ch2.mdb`) и числовой Machine_Type, колонки Path не имея.
  Исправление (build_download_url, services/http_servers.py): (1) имя
  в ссылке всегда приводится к `<имя-до-точки>.zip` (151226ch2.mdb ->
  151226ch2.zip, .zip не меняется) - как файлы физически лежат на
  сервере; (2) при пустом Path/отсутствии колонки папка восстанавливается
  как `Archive/<установка>`: установка - machine_name из таблицы
  machines по числовому Machine (как GetMachineByID в ArchiveFiles.jsp:
  Machine=8 -> Saunders2; колонки ID/Name подбираются по факту, таблицы
  нет - не ошибка) или нечисловое Machine (Saunders1, W2200-1); числовой
  Machine без machines - корень `Archive`; (3) GET /api/http-servers/
  files возвращает новое поле machine_name (имя установки для колонки
  «Установка», HttpFileItem), колонка показывает имя, а не число;
  (4) POST /download принимает machine/machine_name (HttpFileDownloadPayload)
  и строит ту же ссылку - маршрут и фронтенд передают их (HttpFiles.jsx,
  httpServers.js); локальный файл сохраняется с расширением .zip -
  исходное расширение (.mdb) остается у файла внутри архива; (5)
  подтверждено по web.xml эталона: security-constraint/фильтров нет,
  архив /Archive/... отдается Tomcat как статика - сайт-авторизация для
  ссылок не нужна (опциональный Bearer-токен сервера, если задан,
  по-прежнему отправляется). Скачанный zip распаковывается как раньше
  (zip-slip/zip-бомба) и распакованные файлы подключаются как источники.
  Тесты: tests/unit/test_http_servers.py - 4 новых сценария (15 всего):
  build_download_url с папкой установки (machine_name/machines по
  числовому Machine/нечисловое Machine/корень Archive/приоритет Path),
  _machine_folder/_load_machine_names, GET /files с базой как в Main
  (files без Path + machines: Machine=8 -> Saunders2 ->
  /Archive/Saunders2/151226ch2.zip) и сквозной POST /download
  (machine_name -> папка, machine=8 + БД с machines, числовой Machine
  без machines -> /Archive); 2 прежних утверждения обновлены под
  zip-имя (msk_name_1001.db -> msk_name_1001.zip в ссылке, пустой Path ->
  корень Archive). Полный набор 739 проходит (6 skipped -
  контейнеры/драйверы). Документация: docs/http-servers.md (раздел 2:
  zip-имя, папка Archive/<установка>, machines, machine_name,
  авторизация не нужна), PLAN 1.27 P34.12; dist пересобран.

- Задача 21 - ошибка 500 на GET /api/http-servers/files при числовых
  колонках таблицы Files (баг-фикс задачи 17, 2026-12-15). В базах, где
  «Установка» - число (MSSQL: Machine INTEGER, значение 8), список файлов
  с HTTP-сервера падал необработанной ошибкой pydantic `ValidationError:
  Input should be a valid string [type=string_type, input_value=8,
  input_type=int]`: схема HttpFileItem описывает machine как `str | None`,
  а pydantic v2 не приводит int к str автоматически (в отличие от v1),
  сырые значения колонок из БД попадали в схему как есть. Исправление:
  значения колонок Machine/Machine_Type (Установка) и dater/Date (дата
  изменения) приводятся к строке в сервисе list_db_files (None
  сохраняется, как и раньше для Name/Path) и дополнительно защищены
  before-валидатором field_validator схемы HttpFileItem (любой нестрочный
  скаляр -> str для date и machine); скачивание и проверка файла не
  затронуты (фронтенд уже отправляет file_id строкой). Тесты:
  tests/unit/test_http_servers.py - регрессия с таблицей files, где
  Machine/dater - INTEGER (machine=8 -> "8", NULL -> null, сортировка по
  числовой Установке), и прямая проверка приведения в схеме; полный
  юнит-набор проходит (717 тестов, 0 падений). Документация:
  docs/http-servers.md (раздел 2: значения Установки и даты - строки,
  тестов 9).
- Задача 21 - наложение элементов интерфейса при 3 и более открытых таблицах
  на странице «Таблицы» (баг-фикс Этапа 31, 2026-12-14). При открытии
  трех и более вкладок таблиц редакторы всех таблиц отображались
  одновременно: панели инструментов, кнопки и заголовки одних таблиц
  рисовались поверх сеток данных других, интерфейс «склеивался» и часть
  строк становилась нечитаемой. Причина: видимость неактивной вкладки
  выключалась инлайн-стилем `display:none`, но обертка редактора
  одновременно носила Bootstrap-класс `.d-flex`, который объявлен в
  Bootstrap как `display:flex !important` - по каскаду CSS important
  объявление таблицы стилей перебивает обычное инлайн-свойство, поэтому
  `display:none` не действовал никогда (одна таблица выглядела нормой,
  потому что единственный редактор занимал всю высоту; при 2+ редакторы
  делили контейнер, содержимое с min-height сетки 300px вылезало за свою
  долю и наезжало на соседей - заметно с 3 вкладок). Исправление
  (frontend/src/pages/Tables.jsx): переключение видимости вкладок
  выполняется только Bootstrap-классами - активная `d-flex`
  (`display:flex !important`), неактивные `d-none`
  (`display:none !important`), конфликтующие инлайн-стили убраны.
  Скрытые вкладки остаются смонтированными, как и прежде: состояние
  редакторов (фильтры, сортировка, несохраненные правки) не теряется,
  AG Grid при повторном показе вкладки отрисовывает строки сам (Resize
  Observer грида реагирует на смену размеров контейнера). Проверено
  вручную на реальном сервере: 1-4 открытые таблицы (SQLite), активна
  только одна, панели не дублируются; переключение orders/payments/
  products/users - сетка и 44 строки рендерятся сразу; закрытие вкладок
  («✕», «Закрыть все»); узкий экран 1024x700 - вкладки прокручиваются
  горизонтально, наложений нет. Изменен только фронтенд; пересборка
  frontend/dist.
- Чтение строк таблицы MySQL с `%` в имени колонки падало с ValueError
  (2026-12-14). Во вкладке «Таблица» при загрузке данных POST
  /api/connections/{id}/rows возвращал 500: «ValueError: stray % ...
  or unexpected format character '`'» в pymysql cursors (_mogrify,
  query % args) на adapter.select из read_table. Причина: PyMySQL
  подставляет параметры сам, выполняя подстановку query % args над
  текстом запроса (paramstyle pyformat), поэтому одиночный % вне
  плейсхолдера %s воспринимается как начало формата. В текст запроса %
  попадал из имени колонки БД (например, «Доля %»): COUNT(*) с теми же
  фильтрами проходил (в count-запросе имен колонок нет), а SELECT
  страницы - падал; тот же % ломал бы и UPDATE/INSERT/DELETE, и
  фильтры/сортировку по такой колонке. Исправление: MySQL-адаптер перед
  cur.execute() экранирует литеральные % в запросах с параметрами
  (_pyformat_safe_sql) - удваивает их (после подстановки %% снова дает
  %), не трогая плейсхолдеры %s и %(имя)s; при params=None (SQL-консоль)
  текст передается как есть - запросы с '100%' и LIKE '50%' работают
  как раньше. Регрессионные тесты tests/unit/test_mysql_adapter.py:
  страница строк с колонкой «Доля %» на реальном mogrify pymysql без
  сервера (путь трейсбека: build_select_sql -> _pyformat_safe_sql ->
  cur.mogrify; до фикса ValueError, после - имя колонки восстановлено
  на проводе), поиск по такой таблице (паттерны LIKE и литерал ESCAPE
  целы), SELECT/UPDATE/именованные параметры/SQL-консоль на
  мок-соединении. Версия приложения 1.2.3 (видна в `GET /api/health`).
  Полный прогон: 683 passed, 1 skipped.
- Задача 7.2 - сортировка журнала файлов установок по File_ID: при
  повторяющихся значениях File_ID порядок страниц был
  недетерминированным, артефактные строки накапливались при каждом
  листании/переключении (2026-12-13). Доработка задачи 7.1: после
  числового приведения оставались равные значения - журнал `saunders`
  объединяет файлы всех установок, и у каждой установки свой счетчик
  File_ID (27 встречается у установки S-1 и S-2, 112225 - тоже).
  OFFSET-пагинация при равных ключах ORDER BY повторяет строки на
  соседних страницах или пропускает их: «при каждом следующем нажатии
  артефактных строк становится больше». Исправление: за ключами File_ID
  (приведение к числу + сама колонка) идут дополнительные ключи
  сортировки - FileName, Date, Machine, Archive (asc) - порядок строк
  журнала полностью детерминирован, страницы не пересекаются и не теряют
  строки в обоих направлениях сортировки. Семейство типа колонки,
  которое не удалось определить, трактуется как строковое (числовой
  порядок важнее). Интерфейс: строки журнала получают составной React-ключ
  (File_ID + имя файла + индекс) - дубли File_ID больше не дают
  дублирующихся ключей и артефактов отрисовки. Версия приложения поднята
  до 1.2.2 (видна в `GET /api/health`) - по ней можно убедиться, что
  сервер перезапущен на исправленном коде: устаревший (не перезапущенный
  после обновления) процесс продолжал отдавать прежний лексикографический
  порядок. Тесты: unit/test_measure_files.py
  (test_file_list_sort_dup_file_id_pagination - журнал двух установок с
  повторяющимися File_ID: точный порядок desc/asc, пагинация без дублей и
  пропусков, многократные переключения стабильны;
  test_file_id_sorts_tie_breakers - состав ключей ORDER BY: CAST + колонка
  + дополнительные ключи, числовая колонка без CAST, неопределенное
  семейство как строковое). Полный прогон: 584 теста, 0 падений.
- Задача 7.1 - «строки-артефакты» при сортировке журнала файлов установок
  по File_ID (2026-12-13). При обратной сортировке (▼, новые файлы
  первыми) в начале журнала появлялись короткие номера из начала базы
  («27», «37», «40»), а свежие файлы (112225, 112226) уходили ниже; при
  каждом следующем листании/переключении сортировки таких строк
  становилось больше. Причина: колонка File_ID в базе строковая
  (TEXT/VARCHAR/NVARCHAR - как в приемниках, куда журнал saunders
  попал из исходной базы Saunders), ORDER BY по ней сортирует
  лексикографически, а не по числу. Исправление: при строковой колонке
  File_ID журнал сортируется по приведению к числу - SQLite
  `CAST(File_ID AS INTEGER)`, MySQL `CAST(File_ID AS SIGNED)`, MSSQL
  `TRY_CAST(File_ID AS BIGINT)` (нечисловые значения не роняют запрос),
  сама колонка остается вторым ключом сортировки - стабильная
  пагинация; для числовой колонки SQL прежний. Тот же порядок применен
  в строках данных файла при сортировке по File_ID. Тесты:
  unit/test_measure_files.py (test_file_list_sort_text_file_id -
  числовой порядок для TEXT-колонки, артефактов нет, пагинация без
  пропусков и дублей, устойчивость к повторным переключениям;
  test_file_list_text_file_id_filter_and_detail - фильтр и карточка
  файла при строковой колонке), unit/test_sql_dialect.py
  (test_numeric_order_expr_per_dialect,
  test_build_order_by_accepts_raw_order_expression).

### Добавлено

- Задача 7 - сортировка журнала файлов установок по File_ID: прямая и
  обратная (2026-12-13). Вкладка «Файлы измерений», карточка «Журнал
  файлов установок»: заголовок «File_ID» стал кнопкой - клик
  переключает сортировку по возрастанию (▲) и по убыванию (▼); по
  умолчанию - обратная, новые файлы первыми, как в Temperature_Measure
  (File_Select.py). API: новый query-параметр
  `GET /api/measure-files/{id}/files?sort_order=asc|desc` (по умолчанию
  desc - прежнее поведение; недопустимое значение отклоняется 422);
  выбранный порядок действует при пагинации, фильтрации («Найти»/
  «Сброс») и обновлении списка. Тесты: unit/test_measure_files.py
  (test_file_list_sort_order - прямой/обратный порядок, порядок с
  пагинацией и фильтром, отклонение недопустимого значения).
- Задача 9 - проверка доступности сервера чата в настройках Rocket.Chat
  (2026-12-13). Новый REST-эндпоинт `POST /api/alerts/check` (admin) и
  кнопка «Проверить доступность» в разделе «Rocket.Chat: уведомления
  об ошибках»: GET-запрос по адресу из формы (до сохранения) либо по
  сохраненным настройкам; любой HTTP-ответ (включая 4xx/5xx - GET на
  адрес вебхука обычно дает 405/404) означает, что сервер доступен,
  ошибка соединения/таймаут - недоступен; ответ содержит HTTP-статус,
  время отклика и подсказку при сбое; сообщение в чат не отправляется
  (в отличие от кнопки «Проверить»). Тело запроса: mode / url / token /
  timeout_seconds, пустые поля берутся из сохраненных настроек; для
  alert-сервера RoketBot передается X-Alert-Token. Тесты:
  unit/test_alerts.py (check_server_availability: отвечает / HTTP-ошибка
  тоже «доступен» / нет соединения / таймаут / некорректный URL; REST
  /api/alerts/check - адрес из формы и ошибка без URL).

### Исправлено

- Задача 9 - поля настроек Rocket.Chat были заблокированы даже для
  администратора (2026-12-13). Панель «Rocket.Chat: уведомления об
  ошибках» на вкладке «Настройки» не давала ввести параметры сервера
  чата: все поля формы (URL, токен, канал, ...) всегда были disabled.
  Причина: компонент читал из useAuth() несуществующее поле isAdmin -
  оно всегда undefined, и disabled={!isAdmin} срабатывал для всех.
  Исправление: isAdmin вычисляется из роли пользователя
  (user?.role === 'admin'), как на остальной странице «Настройки»:
  администратор редактирует и сохраняет, остальные смотрят только
  чтение.

### Изменено

- Задача 8 - с вкладки «Настройки» (раздел «Rocket.Chat: уведомления об
  ошибках») убрано пояснение о режимах доставки: фраза «Сообщения об
  ошибках по типам (sync, cross_sync, job, query, connection, system)
  уходят в чат: режим «webhook» - ...; режим «alert_server» - ...
  Интеграция по умолчанию выключена» (2026-12-13). Техническое описание
  режимов доставки остается в docs/rocket-chat-alerts.md.

### Добавлено

- Этап 26 - автокоррекция типов колонок приемника при синхронизации
  двоичных данных (rowversion MSSQL -> MySQL, 2026-12-13). Исправлена
  ошибка владельца: синхронизация MSSQL -> MySQL падала на таблицах с
  колонкой типа timestamp (например msk_rk.upsize_ts) с ошибкой
  «Ошибка выполнения SQL в MySQL: (1366, Incorrect string value:
  '\xEF\xBF\xBD' for column `coordinator`.`msk_rk`.`upsize_ts`)» -
  ни TIMESTAMP, ни VARCHAR(100) в приемнике не подходили. Причина: MSSQL
  TIMESTAMP - это синоним ROWVERSION, 8 байт двоичного счетчика строк
  (значения вида 0x00000000036922C3), а не дата/время; движок относил
  его к семейству datetime, декодировал байты в текст с errors=«replace»
  (символы-заменители U+FFFD) и вставлял их в текстовую/временную колонку.
  Что сделано (по-запросу «тип колонки в приемнике менялся автоматически
  при первичной проверке колонок»):

  1. **MSSQL TIMESTAMP классифицируется как rowversion.** Адаптер mssql
     помечает такие колонки data_type=rowversion; rowversion добавлен в
     бинарное семейство типов (values.py) - теперь он попадает в binary
     семейство во всех механизмах (синхронизация, маппинг, экспорты), а
     MySQL TIMESTAMP остается datetime как раньше.

  2. **Автокоррекция типа при первичной проверке колонок** (sync_engine:
     column_type_fixes/apply_column_type_fixes). Если источник бинарного
     семейства (rowversion, varbinary, binary, image, BLOB), а колонка
     приемника - не бинарная (TIMESTAMP, DATETIME, VARCHAR, число), до
     начала переноса данных выполняется ALTER (MySQL: MODIFY COLUMN,
     MSSQL: ALTER COLUMN, Db2: SET DATA TYPE; NULL/NOT NULL сохраняется),
     тип берется из map_type_for_create: rowversion -> VARBINARY(8),
     varbinary(n) -> VARBINARY(n). SQLite не трогается (аффинити хранит
     любые значения), файловые форматы - нет DDL. Изменение пишется в
     журнал прогона (action=fix_column «Колонка приемника 'upsize_ts':
     тип изменен timestamp -> VARBINARY(8)»), в живой лог (фаза schema),
     в статистику прогона fixed_columns/would_fix_columns (пробный
     прогон показывает план без выполнения), в отчет «Сравнить структуры»
     (would_fix_columns). Опция options.auto_fix_types (по умолчанию
     включена, флажок в мастере «Автоматически исправлять тип
     несовместимых колонок приемника»; старые задачи работают как
     включенные).

  3. **Маппинг binary с длиной.** map_type_for_create: varbinary(n)/
     rowversion с известной длиной (<=8000) дают VARBINARY(n) вместо
     BLOB при создании таблиц приемника/автосоздании колонок; без длины
     или длиннее - BLOB/VARBINARY(MAX) как раньше.

  4. **Байты вне UTF-8 больше не дают U+FFFD.** convert_value для
     двоичных данных в текстовую колонку: корректный UTF-8 остается
     текстом, остальные байты уходят hex-строкой (00000000036922c3) -
     без потерь и без символов-заменителей, которые MySQL отклонял
     ошибкой 1366; действует и в перекрестной синхронизации.

  Тесты: unit/test_sync_convert.py (rowversion -> VARBINARY(8), hex
  вместо U+FFFD, ALTER-синтаксис MODIFY/ALTER COLUMN/SET DATA TYPE),
  unit/test_sync_engine.py (автофикс MySQL-приемника, не-бинарные
  источники не трогаются, SQLite пропускается, BLOB -> TEXT-колонку
  хранится hex), unit/test_mssql_adapter.py (TIMESTAMP -> rowversion).
  Документация: README (возможности синхронизации), docs/user-guide.md
  раздел 8 (автокоррекция типов и hex-запись), PLAN 1.16/Этап 26.

- Этап 25 - экспорт таблиц в XLSX и обратный экспорт/удаление файлов
  измерений (2026-12-13). Три операции по запросу владельца:

  1. **Экспорт в XLSX в редакторе таблиц.** Рядом с «Экспорт в CSV»
     появилась кнопка «Экспорт в XLSX»: та же текущая выборка (сортировка,
     фильтры, поиск), до 200 000 строк, лист называется как таблица,
     заголовок жирный, автоширина колонок. REST:
     POST /api/connections/{id}/export/xlsx (тело как у /export/csv);
     журналируется действием table_export_xlsx. Тест:
     unit/test_table_export.py (test_export_filtered_sorted_xlsx).

  2. **Экспорт выбранного файла измерений в формат его установки**
     (вкладка «Файлы измерений», кнопка «Экспорт в формат установки» в
     карточке файла; POST /api/measure-files/{id}/files/{file_id}/
     export-native). Формат определяется типом установки файла: KH7700 ->
     .dbf, TTS-100/CNA-300 -> .mdt, W2200/Saunders -> .mdb (несколько
     таблиц Saunders с именами исходного файла Access: Crystal Data,
     Configuration, Post Process Data, Setup Data, Setup File Headers,
     Temperature Table). Выгружаются данные только одного выбранного
     файла - жестко по File_ID, список файлов в экспорт не входит; имя
     файла берется из журнала (A100.db -> A100.dbf; кириллица передается
     в Content-Disposition по RFC 5987). Поля, добавленные драйверами при
     записи в БД (Этап 19), отбрасываются: FileName/FileSize/File_ID/
     File_MD5/M_Type/Machine и суррогатный ID у KH7700/TTS100;
     Name/Size/Machine/MD5/M_Type/File_ID у Saunders; для архивных файлов
     (Archive<>0) строки читаются из <таблица>_archive. DBF/MDT пишет
     библиотека dbf (cp1251, размер текстовых полей - по данным);
     .mdb собирает новый сервис native_export.py через Jackcess (Java,
     backend/tools/mdb-writer: jar-файлы jackcess/commons-lang3/
     commons-logging Apache License 2.0 + скомпилированный MdbWriter):
     Long Integer/Short/BigInt/Double/Boolean/Date/Text/Memo/OLE по
     типам колонок БД, длина Text - по данным (длиннее 255 - Memo).
     Требуется JRE на сервере (в Docker-образ добавлен
     default-jre-headless, в exe-сборку копируется tools/); без java
     экспорт .mdb отвечает 503 с подсказкой, .dbf/.mdt/xlsx работают.
     Тесты: unit/test_measure_files_native.py (содержимое .dbf/.mdt без
     служебных полей, .mdb читается обратно access-parser'ом, одноименные
     файлы разных установок не смешиваются, 400 для типов без нативного
     формата).

  3. **Удаление всех данных выбранного файла из БД** (кнопка «Удалить
     данные файла из БД» с подтверждением; DELETE
     /api/measure-files/{id}/files/{file_id}, роль editor+, не в режиме
     «только чтение»). Привязка жесткая - по File_ID из пути, имя файла
     нигде не участвует: удаляются строки таблиц данных типа установки
     выбранного файла (основные и архивные; у W2200 - все 6 таблиц
     Saunders; у ТЧХ2200 - также строки по msk_name/RunId из имени
     файла), zip-копия в MS_Files, строка files (files.ID = File_ID) и
     строка журнала saunders - последней. Ответ содержит число
     удаленных строк по каждой таблице; операция пишется в журнал
     (measure_files_delete_data). Тесты: то же файл (данные одноименного
     файла 201 не тронуты при удалении 202, все таблицы Saunders, ТЧХ2200
     по msk/RunId, 404 несуществующего файла, 403 read-only).

- Служебное: mdb-writer (tools/mdb-writer) - MdbWriter.java и .class
  (bytecode Java 11+, собирается javac -encoding UTF-8 -cp "lib/*" -d .
  MdbWriter.java) плюс jar-файлы Jackcess 4.0.5, commons-lang3 3.14.0,
  commons-logging 1.3.1 (Apache License 2.0). Dockerfile: apt-пакет
  default-jre-headless и COPY backend/tools. release.yml копирует tools/
  рядом с exe. Исправлены имевшиеся нарушения линтеров в
  app/services/create_table.py (F401, B904) и форматирование black в
  5 файлах Этапов 22-24, из-за которых ветка падала в CI.

- Этап 24 - синхронизация с созданием отсутствующей таблицы приемника.
  Раньше мастер синхронизации не позволял оставить таблицу приемника
  пустой: если таблицы в приемнике еще не было (типичный случай -
  копирование из MySQL в новую БД SQLite), выбор падал на шаге приемника,
  а запуск задачи завершался ошибкой 404 «Таблица не найдена или не
  содержит колонок». Теперь в шаге приемника есть пункт «-- создать новую
  таблицу --»: задача сохраняется с опцией options.create_target_table,
  и при первом прогоне движок создает таблицу по структуре источника -
  те же колонки с отображением типов под диалект приемника
  (map_type_for_create), NULL/NOT NULL и первичный ключ. Поле «Имя новой
  таблицы» задает имя (пусто - как у источника), префикс схемы в имени
  (dbo.new_table) разделяется корректно. В мультирежиме добавлен флажок
  «Создавать отсутствующие таблицы приемника»: строки без совпадения
  помечаются «будет создана» и получают задачу с именем таблицы
  источника вместо молчаливого пропуска (sync_target_not_matched).
  Пробный прогон и сравнение структур таблицу не создают: отчет
  показывает будущие колонки (target.would_create, create_target_table,
  статистика прогона would_create_table/created_table), в журнале
  прогона - строки create_table / would_create_table. REST: опция в
  SyncTaskOptions (POST /api/sync/tasks, /tasks/batch), флаг
  create_target_table в POST /api/sync/compare; генератор DDL
  build_create_table_sql переехал из sync_database в sync_convert и
  используется движком, синхронизацией баз целиком и cross-sync; для
  файлового приемника DBF создание невозможно
  (sync_structure_unsupported), read_only-приемник отклоняется. Тесты:
  unit/test_sync_engine.py (создание, повторный прогон, dry run без
  записи, 404 без опции, сравнение с would_create, валидация опции),
  unit/test_sync_batch.py (пакет с немедленным прогоном).

- Задача 6.3 - надежный экспорт TTS-100 в файл установки (.mdt) во
  вкладке «Файлы измерений». Две причины, по которым экспорт TTS-100 не
  работал на реальных базах. 1) Складывание типа установки было с
  ошибкой: TYPE_ALIASES содержал ключи в исходном написании («cna-300»,
  «tts-100»), а _fold_type искал по сложенному («cna300») - тип CNA-300
  падал ошибкой measure_files_type_unknown, а в интерфейсе кнопка
  «Экспорт в формат установки» показывалась только для точных ключей
  карты. Теперь псевдонимы хранятся сложенными, фронтенд повторяет
  сглаживание бэкенда (регистр/пробелы/дефисы/подчеркивания) - TTS-100,
  TTS 100, Transat, CNA-300 распознаются везде. 2) Драйвер MDTWrite_1
  (Этап 19) пишет данные TTS-100 в таблицу TTS100/TTS100_archive, а
  экспорт и просмотр строк читали только классическую transat: теперь
  при отсутствии таблицы transat или пустой выборке файла строки
  берутся из таблиц драйвера (списки кандидатов в list_file_rows и
  export_file_native, TYPE_DRIVER_TABLES). Тесты:
  unit/test_measure_files_native.py (экспорт .mdt из TTS100, строки
  файла CNA-300 из таблицы драйвера).

- Задача 6.4 - экспорт файла ТЧХ2200 в формат установки: единый файл
  SQLite .db (вкладка «Файлы измерений», кнопка «Экспорт в формат
  установки (.db)»; POST /api/measure-files/{id}/files/{file_id}/
  export-native). Обратное преобразование переноса To_msql.py
  (репозиторий TCH2200): строки tch2200_measurement_data файла (по
  File_ID, при пустой выборке - по msk_name + RunId из имени файла
  MSK_name_RunId.db) раскладываются обратно по таблицам файла установки
  - Measurement (Id нумеруется заново, поля переноса serial/msk_name/
  batch_id/msk_id/File_ID/суррогатный ID отбрасываются), ItemRun
  (заголовок запуска из tch2200_item_run, при ее отсутствии - из полей
  строк; поля Position/ThermalProfileId/ThermalProfileName/PalletName/
  FileName/ReferenceFrequency возвращаются в ItemRun, BatchUid - из
  batch_id), Item (Serial) и Batch (из tch2200_msk_id: SPC_NAME ->
  FileName, REF_F -> ReferenceFrequency, POWER -> Power, REF_CL ->
  ReferenceCL, POWER_R -> Resistance; таблицы, данных для которых нет,
  пропускаются). Файл собирается встроенным sqlite3 (типы
  INTEGER/REAL/TEXT/BLOB по семействам типов БД) - без java и внешних
  зависимостей. Тест: unit/test_measure_files_native.py
  (test_native_export_tch2200_sqlite - структура Measurement/ItemRun,
  отброшенные служебные поля, выборка по msk/RunId, чужой RunId не
  попадает).

- Задача 6.5 - «Сформировать файл» во вкладке «Файлы измерений» при
  выбранном файле выгружает данные этого файла (как «Экспорт в формат
  установки»: только его строки, без служебных полей БД) в выбранном
  формате CSV или XLSX; без выбранного файла кнопка работает как
  раньше - выгружает выборку журнала по фильтрам. Реализовано
  параметром format эндпоинта export-native (native - файл установки,
  csv/xlsx - те же данные): XLSX - по листу на таблицу (W2200 - 6
  листов Saunders, ТЧХ2200 - Measurement/ItemRun/...), CSV у нескольких
  таблиц - с колонкой «Table»; новые хелперы export_tables_to_csv и
  export_tables_to_xlsx (services/export.py). Тесты:
  unit/test_measure_files_native.py (CSV и XLSX выбранного файла,
  неизвестный format отклоняется валидацией).

### Исправлено

- Этап 27 - экспорт ТЧХ2200 в SQLite при составном PRIMARY KEY в таблице
  данных (2026-12-13). Экспорт файла измерений ТЧХ2200 в единый файл
  SQLite (.db, POST /api/measure-files/{id}/files/{file_id}/
  export-native) падал ошибкой «sqlite3.OperationalError: table
  "Measurement" has more than one primary key», если таблица данных в БД
  (tch2200_measurement_data) имеет составной первичный ключ - как в
  рабочей MySQL координатора. Причина: адаптер MySQL помечает
  primary_key=True каждую колонку составного ключа (KEY='PRI'), эти флаги
  попадали в чанк Measurement рядом с суррогатным Id, и CREATE TABLE
  получал два и более инлайновых PRIMARY KEY, что SQLite не допускает.
  Исправление двух уровней:

  1. **Флаги PK колонок БД не переносятся в файл установки**
     (measure_files: _strip_pk при сборке чанков ТЧХ2200). Ключ таблиц
     файла установки - суррогатный Id, который чанк добавляет сам;
      колонки-члены ключа БД (RunId, N, ...) остаются обычными данными.

  2. **Составной ключ в сборщике SQLite** (native_export:
     export_tables_to_sqlite_bytes). Если передано несколько колонок с
     primary_key=True, ключ выносится в табличное ограничение
     PRIMARY KEY ("a", "b") вместо нескольких инлайновых (SQLite
     допускает только один инлайн PRIMARY KEY); единственная ключевая
     колонка остается инлайн (для INTEGER - rowid-алиас).

  Тесты: unit/test_measure_files_native.py
  (test_native_export_tch2200_composite_pk - полный сценарий ошибки на
  таблице с PRIMARY KEY (ID, RunId), test_sqlite_export_composite_primary_
  key - табличное ограничение в сборщике).

- Задача 6.2 - список таблиц источника MSSQL в мастере синхронизации.
  При выборе MSSQL источником во вкладке «Синхронизации» список таблиц
  не появлялся, хотя во вкладке перекрестной синхронизации работал:
  мастер загружал полное дерево /tree c include_columns=true (N+1
  тяжелых запросов INFORMATION_SCHEMA по всем таблицам всех баз), на
  MSSQL оно грузится дольше таймаута axios 30 секунд - запрос
  обрывался, таблицы не показывались. Мастеру колонки не нужны (их
  дает «Сравнить структуры»): fetchConnectionTree получил опции
  includeColumns/timeout, мастер синхронизации (а также вкладки «Запись
  файлов» и «Мост файлов», которым нужны только имена таблиц) грузит
  легкое дерево без колонок с таймаутом 120 с - как легкий список
  таблиц в перекрестной синхронизации. Дополнительно дерево на
  бэкенде не падает целиком (HTTP 500), если у отдельной таблицы не
  читаются колонки: такая таблица показывается без колонок, остальные -
  целиком. Тесты: существующие unit-наборы (connections, sync,
  measure-files) без регрессий.

- Настройки, создание новой БД SQLite: при выборе папки в обозревателе в
  режиме «Один файл» сервер отвечал «Файл БД уже существует», хотя папка
  существовала и создать в ней БД было нельзя - приходилось вручную
  дописывать несуществующий путь. Причина: обозреватель (режим
  sqlite_files допускает выбор и файла, и папки) возвращал путь папки, а
  форма настроек не переключала режим, и папка попадала в params.file_path
  с флагом create_new. Теперь FileSystemBrowser передает признак папки
  (onSelect(path, isDir)), форма настроек автоматически переключается в
  режим «Папка» при выборе папки и в «Один файл» при выборе файла БД, а
  бэкенд при create_new в режиме одного файла отвечает понятной ошибкой
  sqlite_target_is_folder с подсказкой включить режим «Папка» и указать
  имя файла (раньше - вводящее в заблуждение «Файл БД уже существует»).
  Тест: unit/test_sqlite_create_connection.py
  (test_create_new_sqlite_folder_instead_of_file).

### Добавлено

- Этап 23 - вкладка «Создание таблиц»: визуальный редактор колонок, из
  которого сервер собирает CREATE TABLE под диалект выбранной СУБД и
  выполняет его. Раньше новую таблицу можно было создать только сырым
  SQL-запросом; теперь на отдельной вкладке оператор выбирает подключение
  и базу, задает имя таблицы и описывает колонки: имя, тип из 12
  семантических (int/bigint/smallint/decimal/float/boolean/varchar/text/
  date/time/datetime/blob с параметрами длины и точности), флажки первичного
  ключа, NOT NULL, UNIQUE, автоинкремента и DEFAULT. Диалектные отличия
  берет на себя бэкенд: AUTOINCREMENT (SQLite), AUTO_INCREMENT (MySQL),
  IDENTITY(1,1) (MSSQL), GENERATED ALWAYS AS IDENTITY (Db2); NVARCHAR у
  MSSQL, CLOB у Db2, ENGINE=InnoDB у MySQL и т.д. Валидация: хотя бы одна
  PK-колонка, дубликаты имен, автоинкремент только для целых типов,
  конфликт имен таблиц (409 table_already_exists). Значения DEFAULT
  проверяются по типу колонки и пишутся экранированными литералами -
  произвольный SQL через DEFAULT или имя таблицы/колонки внедрить нельзя
  (проверено тестом на инъекцию). REST: POST /api/connections/{id}/
  create-table (права editor, read_only-подключения отклоняются с 403);
  ответ содержит выполненный DDL и длительность, операция журналируется
  как table_create. Фронт: страница /create-table «Создание таблиц» в
  меню рядом с «Таблицами» - таблица колонок с добавлением/удалением/
  перестановкой строк, несовместимые флажки блокируются, ошибка и итог
  с DDL выводятся на страницу. Попутно исправлен дефект вёрстки всех
  страниц: класс min-w-0 (не входящий в Bootstrap) не задавал
  min-width: 0, и flex-контейнер с широкой таблицей распирал layout;
  теперь styles.css определяет настоящий .min-w-0. Тесты:
  unit/test_create_table.py (создание через API с проверкой structure,
  409/400/403-ветки, инъекции через DEFAULT и имя).
- Запись файлов: Machine и M_Type выбираются оператором из справочника
  machines базы-приемника. Раньше при записи файла установок драйверы
  KH7700/TTS100/Saunders писали в колонки Machine и M_Type имя драйвера
  («KH7700», «Saunders»); теперь на вкладке «Запись файлов» оператор
  выбирает установку по Name из таблицы machines выбранного приемника,
  и в колонку Machine записывается machines.IP, в M_Type (и Machine_Type
  в files) - machines.M_Type. Список установок - GET
  /api/driver-write/machines?db_connection_id=... (Name, IP, M_Type, Type,
  Function; имя таблицы machines переопределяется вместе с остальными
  таблицами драйвера - ключ machines). Для драйверов, пишущих эти колонки
  (KH7700, TTS100, Saunders), выбор установки обязателен: REST-запуск без
  нее возвращает 400 machine_not_selected, неизвестное имя - ошибка
  прогона machine_not_found; W2200 эти колонки не пишет, выбор для него
  необязателен. Выбранная установка видна в живом логе («Установка
  оператора: ...»), в статистике и журнале прогонов (колонка «Установка»:
  Name и IP). Тесты: unit/test_driver_write.py (справочник machines в
  sqlite-приемнике, значения Machine/M_Type во всех таблицах записи,
  400/404 без установки или с неизвестным именем).
- Этап 22 - MSSQL без Microsoft ODBC Driver: драйвером по умолчанию стал
  pymssql (TDS через встроенный FreeTDS), установка Microsoft ODBC Driver 18
  больше не требуется ни в Linux, ни в Windows. Раньше подключение к MSSQL
  без системного ODBC-драйвера падало с ошибкой «Драйвер pyodbc не
  установлен. Установите pyodbc и Microsoft ODBC Driver 18.»; теперь
  достаточно pip install pymssql (пакет входит в requirements.txt).
  params.driver_backend = "pyodbc" выбирает прежний ODBC-драйвер для
  окружений, где он уже настроен. Шифрование TDS обязательно по умолчанию
  (encryption='require', как Encrypt=yes у ODBC Driver 18), params.encryption
  (off/request/default/require) и params.tds_version настраиваются для
  старых серверов. qmark-плейсхолдеры (?) из сервисов и SQL-запросов
  оператора подставляются в запрос литералами вне строк и комментариев
  (формат pyformat самого pymssql не используется: % в тексте запроса -
  LIKE '50%', FORMAT - ломал бы его подстановку). Транзакции pymssql -
  переключением autocommit(False) -> commit()/rollback() ->
  autocommit(True); отмена запроса - attention-пакет TDS. Интеграционный
  тест поддерживает выбор драйвера через TEST_MSSQL_DRIVER
  (pymssql/pyodbc). Тесты: unit/test_mssql_adapter.py (подстановка
  литералов с O'Brien/%/кириллицей, транзакции, оба бэкенда).
- Создание новой БД SQLite в указанной папке (Этап 22): в «Настройках»
  для sqlite в режиме папки галочка «Создать новую БД в этой папке» и
  поле имени файла (params.create_new + params.new_db_name) - сервер
  создает пустой файл БД прямо в выбранной папке, расширение .db
  добавляется при отсутствии, и новая база сразу видна в дереве
  метаданных отдельной базой (подхватывается режимом папки). Имя файла не
  может содержать путь (sqlite_invalid_db_name), файл в папке - уникален
  (sqlite_file_exists). В режиме одного файла (Этап 20) недостающие
  каталоги в пути нового файла создаются автоматически (parents=True);
  файл без расширения получает .db. Папку или существующий файл БД можно
  выбрать встроенным обозревателем сервера: режим browse sqlite_files
  (GET /api/files/browse?mode=sqlite_files - папки и файлы
  .db/.sqlite/.sqlite3/.db3), кнопка «Выбрать…» в форме подключения.
  Тесты: unit/test_sqlite_create_connection.py (создание в папке,
  квалифицированные имена файл.таблица, ошибки, browse), test_dbf_mdt.py
  (browse sqlite_files).

### Изменено

- «Файлы просмотр»: условные колонки файла в таблице основных
  параметров. Для MDT (TTS100) - F0L_MHZ и FL_MHZ, для DBF (KH7700) -
  FL и все SSCAN_FS*/SSCAN_RS* (сканирование спуров): колонка
  выводится, только если она есть в файле и хотя бы в части строк ее
  значение отлично от 0 (в реальных файлах измерений эти поля часто
  заполнены нулями - тогда колонки не показываются). REST: GET /data
  возвращает extra_columns (список условных колонок) и extra в каждой
  разобранной строке (значения по именам колонок). Тесты: ненулевые
  F0L/FL_MHZ, FL + SSCAN_FS1/SSCAN_RS1, скрытие при нулевых.

### Изменено

- «Файлы просмотр»: убраны длинные пояснения в интерфейсе (описание
  вкладки с перечислением типов файлов, строка «Тип файла», подробное
  сообщение о пустой таблице) - тип файла показывает бейдж рядом с
  кнопкой «Обновить», сокращены подсказки.

### Исправлено

- Страница «SQL-запросы»: в выпадающем списке баз показывались базы
  предыдущего (например, MySQL) подключения при выборе MSSQL (Этап 22.2).
  Список строился по тяжёлому дереву /tree (все колонки всех таблиц всех
  баз - на MSSQL грузится секунды) и не сбрасывался при смене источника:
  пока грузилось новое дерево, в списке оставались чужие базы, их и
  выбирали - выполнение запроса открывало MSSQL-соединение к базе с чужого
  сервера, и вход отклонялся (18456). Вкладка «Таблицы» при этом работала
  верно, потому что берёт список лёгким эндпоинтом /databases. Теперь
  выпадающий список питается тем же лёгким GET /connections/{id}/databases
  (список доступных логину баз, как во вкладке «Таблицы»): при смене
  источника список сбрасывается сразу, ответ другого подключения не может
  его затереть (защита от устаревших ответов), на время загрузки показывается
  «базы загружаются…»; дерево /tree грузится отдельно только ради
  автодополнения таблиц/колонок в редакторе и на выбор БД не влияет.
- MSSQL: ошибка 18456 («Login failed») при выполнении запросов и сценариев
  при том, что «Тест подключения» проходит (Этап 22.1). Причина: дерево
  метаданных строилось по всем базам sys.databases (включая системные,
  OFFLINE и недоступные логину), страница SQL-запросов автоматически
  выбирала первую базу из дерева и отправляла её в payload.database -
  сервер открывал новое соединение именно к этой базе, и вход отклонялся
  парой 4060 (severity 11, cannot open database) + 18456 (severity 14,
  login failed), которую pymssql показывает как 20018 + 20002. Теперь
  list_databases возвращает только ONLINE-базы с HAS_DBACCESS(name) = 1,
  страница запросов выбирает БД, сохранённую в параметрах подключения
  (а не первую попавшуюся), недоступная база помечается в дереве
  (DatabaseTreeNode.error) и исключается из выпадающего списка вместо
  падения всего дерева с HTTP 500. Ошибки подключения расшифровываются в
  понятное сообщение (_explain_mssql_connect_error: 18456 с базой -
  проверить доступ логина к базе/db_datareader; 18456 без базы -
  логин/пароль или отключенный логин; 20002/20009 - недоступен
  сервер/порт, именованный экземпляр, TLS/TDS-версия; 20017 - обрыв
  согласования), в конце сохраняется исходный текст драйвера. Тесты:
  test_mssql_adapter.py - фильтр list_databases, расшифровка ошибок.
- «Файлы просмотр»: пустая таблица «нет строк данных измерений» при
  подключении DBF-источника папкой (010211-1a4.MDT и др.). Тип файла
  определялся только по расширению пути подключения - у папки расширения
  нет, file_type=None и строки не разбирались. Теперь тип определяется
  по сигнатуре колонок выбранной таблицы (RINGPOS/F0_MHZ - TTS100,
  XTALROW - KH7700, strCrystalID - W2200) в дополнение к расширению:
  GET /data возвращает разобранные параметры для любой таблицы папки
  (в т.ч. со смешанными файлами .mdt + .dbf), GET /tables помечает тип
  файла каждой таблицы (колонка «Тип файла» в списке таблиц). Тесты:
  detect_file_type_by_columns, смешанная папка .mdt + .dbf, /data без
  table.

### Добавлено

- Вкладка «Файлы просмотр» (Этап 21): просмотр содержимого файлов,
  подключенных как источники (kind=dbf/mdb), в удобном для оператора виде
  по типу файла - MDB - файлы данных W2200 (Saunders), MDT - файлы данных
  TTS100 (Transat), DBF - файлы данных KH7700. Основные параметры
  выводятся таблицей по образцу рабочей обработки
  DashBoard_New/Temperature_Measure (ветка Main_current_work): Позиции |
  Temp | Freq (F) | R | Q | C0 | C1 | L | Rsp1 | Frsp1. KH7700: позиция
  XTALROW, частота FS/FL (FL - в нагрузке), R RS, спуры DLD_RS1/DLD_FS1 -
  ослабление нежелательных резонансов Rsp1 = -20·log10(R/SPUR_1), дБ
  (Make_Measure.add_spur). TTS100: позиция RINGPOS, температура SETPOINT,
  частота F0_MHZ/FL_MHZ, R R_OHMS, Q Q_K, C0 C0_PF, C1 C1_FF, L L1_MH
  (Analyze_Data.get_file_inf_TTS100). W2200: позиции strCrystalID,
  частота восстанавливается из fFrequencyPPM к опорной частоте
  fReferenceFrequency (Post Process Data), R fRr, C0/C1/L - fC0/fC1/fL.
  Saunders-пустые значения 1e+30 отбрасываются. Переключатель «Все
  колонки файла» показывает исходные колонки таблицы; справочник таблиц
  файла с количеством строк и выбором любой таблицы. REST:
  GET /api/file-sources/{id}/tables, GET /api/file-sources/{id}/data.
  Тесты: unit/test_file_sources.py (разбор параметров, спуры, ppm-частота,
  DEF-значения, API, границы).
- Вкладка «Файлы измерений» (Этап 20, 2026-12-12): просмотр файлов с
  установок по паттерну Temperature_Measure (DashBoard_New, ветка
  Main_current_work). Список установок (machines, Function=Measure),
  журнал файлов (saunders) с фильтрами filename/file_id/machine_name/
  machine_type и пагинацией (File_ID DESC, как в File_Select.py), карточка
  файла (files + machines: тип, серийный номер, поверка, признак архива),
  строки данных файла из таблицы его типа установки (KH7700, transat,
  crystal data, tch2200_measurement_data; автоматический выбор _archive-
  таблицы при Archive<>0; для ТЧХ2200 - выборка по msk_name/RunId из имени
  файла msk_name_RunId.db). Имена таблиц настраиваются параметрами
  запроса. REST: /api/measure-files/{id}/machines, /files, /files/{fid},
  /files/{fid}/rows, POST /files/{id}/export.
- Формирование файла по данным БД (Этап 20): POST
  /api/measure-files/{id}/export выбирает данные по filename / file_id /
  machine_name / machine_type и формирует CSV (UTF-8 BOM) или XLSX - со
  строками данных каждого выбранного файла (колонки File_ID, FileName,
  Machine_Name, Machine_Type + колонки таблицы данных) или только списком
  файлов; пустая выборка - 404 measure_files_empty.
- Создание новой SQLite БД (Этап 20): в «Настройках» для sqlite в режиме
  одного файла галочка «Создать новый файл БД» (params.create_new) -
  сервер создает пустой файл БД; ошибки sqlite_file_exists /
  sqlite_folder_missing. Файл служебной БД сервера запрещено указывать
  как пользовательское подключение (sqlite_service_db_forbidden) - как при
  создании, так и при обычном подключении.
- Копирование части данных в перекрестной синхронизации (Этап 20):
  параметр limit_rows (поле «строк на таблицу (часть данных)» на вкладке
  и в payload задания планировщика) - прогон переносит только первые N
  строк источника (режимы addrows/full/upsert; валидация
  invalid_cross_sync_limit). Пользовательские SQLite-БД (не staging)
  участвуют на любой стороне синхронизации: MySQL->MySQL,
  MySQL/MSSQL->SQLite - движок и sql_dialect универсальны, ограничение
  было только в списке подключений на вкладке (теперь «MSSQL ↔ MySQL ↔
  SQLite»).
- Исправлен линтер CI: ruff 0.17/black 24.8 на HEAD ветки падали
  (26 ошибок ruff, 21 файл black) - исправлены сортировка импортов,
  zip(strict=), слепые pytest.raises(Exception) заменены на AppError,
  файлы отформатированы black.
- Вкладка «Запись файлов» - драйверная запись файлов результатов
  специализированных установок в БД по логике Main/servlets/SyncFiles
  (Этап 19, 2026-12-12). Драйверы: KH7700 (.dbf, DBFWrite/CopyDBF - построчная
  запись в таблицу KH7700 с метаданными файла в каждой строке, addFilesData),
  TTS100 (.mdt как DBF, MDTWrite_1 - таблица TTS100), W2200 (.mdb,
  WriteRunsW2200 - 7 таблиц Access -> Runs_<имя> с Runs_ID и метаданными в
  Run_files), Saunders (.mdb, MdbWrite.copyDBSaunders - 6 таблиц с
  нормализацией колонок). На вкладке выбирается файл-источник и сервер
  MySQL (или sqlite для тестов); названия таблиц заданы как в драйверах
  по умолчанию и редактируются оператором (поля с плейсхолдерами, для
  тестовых баз - свои имена); несуществующие таблицы создаются
  автоматически по колонкам источника.
- Служебная запись драйверов в БД (Этап 19): запись в files (флаг
  WriteBD=1, FilesUpdate), строка в saunders (dbWrite: FileName, Size,
  Machine, File_ID, Date), метаданные в Run_files для Run-файлов
  (WriteRunsFiles.UpdateTable) и zip-копия данных в MS_Files
  (WriteToMSFiles) - имена всех таблиц по умолчанию тоже редактируются.
- Живой лог и журнал драйверной записи - оба с очисткой (Этап 19):
  строки прогона (фазы start/prepare/read/schema/writing/finish, уровни,
  счетчики строк/таблиц/созданных) через LIVE_LOG_STORE + WebSocket
  (bridge_log с driver_run_id), под-вкладка «Живой лог» с фильтрами,
  поиском, автопрокруткой, кнопками «Очистить»/«Очистить все логи»/
  «Остановить»/«Скачать .log»; журнал driver_runs (направление, файл,
  сервер, пользователь, статистика, итоговый статус) на под-вкладке
  «Журнал» с «Очистить журнал» и «Удалить» по прогону; выполняющиеся
  прогоны при очистке сохраняются. REST: POST /api/driver-write/run
  (202, фоновый поток), /runs, /live-logs с очисткой. Тесты:
  tests/unit/test_driver_write.py (7 тестов: каталог, журнал+очистка,
  полный прогон KH7700 с переопределением имен таблиц и проверкой
  files/saunders/MS_Files, фоновый REST-запуск, ошибки параметров).

- Вкладка «Файл ↔ БД» - мост между открытым файлом и MySQL в обе стороны
  (Этап 18, 2026-12-11). Новая страница /file-bridge повторяет серверные
  паттерны Main/servlets/SyncFiles (MdtWrite/WriteRunsFiles/Files.dbWrite):
  «Записать открытый файл в БД MySQL» - таблица открытого файла
  (.dbf/.mdt-подключение или staging SQLite) переносится в таблицу MySQL
  пакетами по 500 строк в одной транзакции с откатом при сбое (режимы
  «заменить»/«дописать», автосоздание таблицы по колонкам источника);
  «Превратить таблицу БД в файл» - обратное направление (аналог
  CSVWrite/DBFWrite): таблица MySQL выгружается пакетами в новый .dbf в
  каталоге bridge_dir (data/bridge, настраивается config.ini [files]/
  BRIDGE_DIR) и автоматически регистрируется как dbf-подключение, так что
  файл сразу «открыт» в приложении. Прогон выполняется в фоне (202 +
  кнопка «Остановить» между пакетами).
- Живой лог и журнал моста - оба с очисткой (Этап 18). Живой лог:
  строки прогона (фаза, уровень, сообщение, счетчики) пишутся в кольцевой
  буфер сервера и транслируются по WebSocket (события bridge_log), вкладка
  «Живой лог» показывает их в реальном времени с фильтрами уровней,
  поиском, автопрокруткой, инкрементальной догрузкой after_seq и кнопками
  «Очистить»/«Очистить все логи» (REST DELETE /api/file-bridge/live-logs;
  выполняющиеся прогоны продолжают писать). Журнал: каждый прогон
  попадает в таблицу bridge_runs (направление, режим, файл, таблица,
  пользователь, статистика, итоговый статус); вкладка «Журнал» с таблицей
  прогонов, кнопками «Очистить журнал» и «Удалить» по прогону
  (DELETE /api/file-bridge/runs; выполняющиеся прогоны сохраняются, их
  статистику дописывает поток прогона). Тесты:
  tests/unit/test_file_bridge.py (7 тестов: журнал, очистки, REST,
  полный прогон движка, фоновый запуск).
- Автоимя mdb-подключения по имени файла с числовым индексом и полем правки
  оператором (Этап 17, 2026-12-11). При загрузке файла Access (.mdb/.accdb/
  .qcc/.run) поле «Имя подключения» в карточке загрузки подставляется
  автоматически по имени файла без расширения (sales.mdb - «sales») и
  остается редактируемым: автообновляется при смене файла, пока оператор не
  ввел свое имя (очистка поля возвращает автоимя); занятое имя получает
  числовой индекс - sales, sales (2), sales (3), как копии в проводнике;
  фактическое имя показывается в сообщении после загрузки (подсказка про
  индекс, если имя занято). Серверная логика имени (auto по файлу, индекс
  при дубликате, имя оператора) уже была готова из Этапа 15; изменен только
  фронтенд карточки загрузки (Files.jsx).
- Ручное удаление файловых подключений вместе с загруженными файлами
  (Этап 17, 2026-12-11). Кнопка «Удалить» в списке файловых источников
  (страница «Файлы», виды dbf/mdb) и удаление в «Настройках» теперь удаляют
  не только запись подключения, но и загруженный на сервер файл из каталога
  загрузок (upload_dir) - раньше файл оставался на диске навсегда, его не
  убирала даже плановая очистка. Удаляется только файл, загруженный через
  форму (маркер params.original_filename) и принадлежащий одному этому
  подключению; файлы, указанные серверным путем, staging-файлы и чужие
  файлы не затрагиваются. DELETE /api/connections/{id} вместо 204 возвращает
  200 с итогом: id, name, kind, file_path, file_deleted, freed_bytes;
  сообщение в UI показывает освобожденное место. Заодно исправлено
  журналирование удаления: событие connection_delete писалось ПОСЛЕ удаления
  записи и молча терялось из-за внешнего ключа operation_log.connection_id
  (теперь connection_id в details, а не в колонку). Тесты:
  tests/unit/test_mdb_upload.py (автоимя, индекс, удаление файла),
  test_connections_api.py (ответ DELETE).
- Чистый Python-бэкенд чтения Microsoft Access без pyodbc/Access Database
  Engine и без системных пакетов (Этап 16, 2026-12-12). При открытии .mdb на
  Windows без Access Engine сервер раньше падал с «Драйвер pyodbc не
  установлен. Установите pyodbc и Microsoft Access Database Engine.» - теперь
  `detect_mdb_backend()` в авто-режиме выбирает первый доступный бэкенд из
  цепочки pyodbc + ODBC-драйвер Access -> mdbtools -> access-parser (чистый
  Python, входит в requirements.txt), а явное значение `params.mdb_backend`
  (`pyodbc`/`mdbtools`/`python`/`pure`) имеет приоритет. Новый бэкенд
  работает по той же схеме, что mdbtools: таблицы, колонки, первичный ключ и
  строки читаются access-parser'ом (Jet3/Jet4/ACE), данные зеркалируются в
  SQLite в памяти, поэтому SELECT с фильтрами, JOIN и агрегатами работает;
  запись через него запрещена (как и через mdbtools) с понятной ошибкой.
  Типы колонок Jet приводятся к нормализованному виду (INTEGER, REAL,
  NUMERIC, DATETIME, VARCHAR(n) с пересчетом длины UTF-16 Jet4 в символы),
  datetime/date/Decimal конвертируются в строки и float для зеркала.
  `GET /api/files/mdb/capabilities` дополнительно возвращает карту `backends`
  по всем трем вариантам (доступность, driver, read_write_supported, detail);
  фронтенд показывает дружелюбную подпись «чистый Python (access-parser)».
  Тесты: tests/unit/test_mdb_python_backend.py (реальный файл Jet4 из
  репозитория access-parser: таблицы, колонки, PK, строки, SELECT, режим
  папки с .qcc/.run, авто-фолбэк, загрузка .qcc/.run).
- Расширения .qcc и .run считаются файлами Microsoft Access (Этап 16):
  загрузка через браузер (принимает .mdb/.accdb/.qcc/.run), режим папки и
  ручные подключения (файл или папка) видят их наравне с .mdb/.accdb,
  квалифицированные имена вида "base.qcc"."Table" работают в SELECT.
  Список расширений единый - `MDB_FILE_EXTENSIONS` в адаптере mdb, его же
  использует лимит загрузки (`allowed_extensions` в ответе
  `GET /api/files/mdb/limits`).
- Автоимя подключения по имени MDT/DBF-файла с числовым индексом при
  дубликате (Этап 15, 2026-12-12). При создании подключения к файлу .mdt/.dbf
  (карточка MDT на странице «Файлы»: путь на сервере или загрузка с клиента)
  поле «Имя подключения» подставляется автоматически по имени файла без
  расширения (010211-1a4.MDT -> «010211-1a4») и остается редактируемым для
  оператора; если имя пустое или уже занято, сервер генерирует его по файлу и
  добавляет числовой индекс первого свободного номера: «010211-1a4 (2)»,
  «010211-1a4 (3)» - как копии в проводнике (раньше загрузка получала суффикс
  `#<uuid>`, а создание через POST /api/connections отвечало ошибкой 409
  duplicate_connection). Общий хелпер `unique_connection_name` в
  services/connections.py (сравнение без учета регистра, защита от гонок -
  до 5 повторов вставки с пересчетом индекса); тот же числовой индекс теперь
  применяется и к загрузкам .mdb/.accdb. Пустое имя в POST /api/connections
  допустимо для kind=dbf (имя берется из folder_path: stem файла или последний
  сегмент папки), для остальных видов - прежняя ошибка invalid_connection_name.
- Поддержка префикса псевдобазы `dbf.` в SQL-запросах к DBF/MDT (Этап 15):
  дерево источников показывает единственную базу «dbf», и запросы оператора
  вида `SELECT * FROM "dbf"."010211-1a4"` или `dbf."010211-1a4"` теперь
  работают - перезапись strip_dbf_pseudo_schema в DBF-адаптере убирает
  префикс до передачи SQL в зеркало SQLite (строковые литералы не
  затрагиваются, запись вида `dbf.measure.mdt` считается файловой и
  превращается в таблицу «measure», как в _resolve_dbf_file). Тесты:
  tests/unit/test_dbf_mdt.py.
- Перекрестная синхронизация MSSQL ↔ MySQL в планировщике (Этап 14, 2026-12-12) -
  новый тип задания `cross_sync`: payload совпадает с телом
  `POST /api/cross-sync/run` (source/target, tables, mode, stop_on_error,
  batch_size, column_map, lot_rk_options); прогон каждой таблицы списка -
  отдельная запись `cross_sync_runs` и отдельный живой лог, уже
  синхронизирующаяся таблица пропускается, сводка пишется в `job_runs`.
  Создание задания: карточка «Запуск по расписанию» на вкладке «MSSQL ↔ MySQL»,
  тип «Перекрестная (MSSQL ↔ MySQL)» на странице «Задания» или
  `POST /api/jobs`. Миграция CHECK-констрейнта таблицы `jobs` выполняется
  автоматически безопасным паттерном (данные сохраняются). Валидация payload -
  в services/jobs.py; выполнение - run_cross_sync_job в services/cross_sync.py;
  тесты - tests/unit/test_jobs_cross_sync.py; docs/cross-sync.md.
- Сопоставление полей перекрестной синхронизации по логике SyncLots.java
  (Этап 14): отдельный модуль services/cross_field_map.py переносит
  `setTables()` (пары таблиц mySQL -> MSSQL), `LotsFields()` (карта полей
  LotRK) и `getTableFields()` (позиционное слияние колонок - i-я колонка
  источника к i-й колонке приемника; несовпадение числа колонок - откат к
  сопоставлению по именам, как «ОШИБКА Несовпадения полей» в Java). Цепочка
  стратегий: явная карта -> map-таблица с полями в одной из баз ->
  встроенная карта LotsFields -> позиционное слияние -> по именам. Выбор
  стратегии пишется в живой лог; просмотр без запуска прогона -
  `GET /api/cross-sync/field-map` и кнопка «Поля» в строке таблицы на вкладке.
- Map-таблица с полями в одной из баз (Этап 14, отдельная логика): если в
  приемнике или источнике есть таблица сопоставления полей (имя -
  `app_settings` `cross_sync.field_map_table`, по умолчанию `TableFields`;
  колонки `table/table_name/...`, `source|src|mysql`, `target|dst|mssql`),
  карта полей берется из нее; строки фильтруются по имени таблицы,
  направление задается колонками (`source/target` - «источник -> приемник»,
  `mysql/mssql` - по типам подключений). Пример схемы - docs/cross-sync.md.
- Ограничение режима lot_rk парой LotRK ↔ ИзвещенияЗаказыНомераИзделий
  (Этап 14): прогоны lot_rk с другими таблицами отклоняются ошибкой 400
  `cross_sync_lot_rk_table_only` (и при валидации задания планировщика);
  остальным таблицам MSSQL - стандартные режимы `addrows`/`full`/`upsert`
  по всем полям. Имя mySQL-таблицы распознается без учета регистра; при
  выборе режима на вкладке имена пары подставляются автоматически.

### Исправлено

- Ошибка «Ошибка чтения MDB: no such table: mdb.<имя таблицы>» при открытии
  таблицы загруженного файла Access в гриде «Таблицы», CSV-экспорте,
  структуре, фильтрах и синхронизациях (Этап 17, 2026-12-11). Причина та же,
  что у DBF в Этапе 15: у одиночного файла .mdb list_databases возвращает
  псевдобазу «mdb» для дерева источников, фронтенд передает ее как database,
  resolve_table подставлял ее схемой, и qualify_table собирала
  `FROM [mdb].[Таблица]` - а зеркало SQLite MdbAdapter в режиме одного файла
  единая база без схем. В services/sql_dialect.py для kind=mdb квалификатор
  не добавляется, если схема - не имя файла Access (.mdb/.accdb/.qcc/.run);
  режим папки работает как раньше (каждый файл - ATTACH-схема зеркала).
  Регрессионные тесты: tests/unit/test_sql_dialect.py
  (test_qualify_table_mdb_single_file_ignores_pseudo_database),
  tests/unit/test_mdb_python_backend.py
  (test_read_table_with_pseudo_database_no_such_table_fixed).
- Ошибка «Ошибка чтения DBF: no such table: dbf.010211-1a4» (и dbf.2209253)
  при открытии таблицы MDT-файла в гриде «Таблицы», CSV-экспорте и структуре
  (Этап 15, 2026-12-12). Причина: qualify_table для kind=dbf подставляла
  псевдобазу «dbf» из list_databases как префикс-схему в SQL
  (`FROM "dbf"."010211-1a4"`), а зеркало DBF-адаптера - единая SQLite-база
  без схем, таблица называется по имени файла без расширения. Исправлено в
  services/sql_dialect.py (для dbf квалификатор схемы/базы не добавляется);
  то же исправление чинит доступ к таблицам DBF/MDT в синхронизациях и
  перекрестной синхронизации. Регрессионный тест:
  tests/unit/test_dbf_mdt.py::test_mdt_read_table_with_pseudo_database.
- Ошибка «sqlite3.OperationalError: no such table: main.sync_runs_legacy»
  при удалении прогона из журнала (Этап 14, 2026-12-12). Причина: миграция
  статуса `stopped` переименовывала `sync_runs` в `sync_runs_legacy`
  (ALTER TABLE RENAME) - SQLite переписывал внешний ключ `sync_details` на
  `REFERENCES sync_runs_legacy`, после удаления legacy-таблицы любая запись
  в `sync_details` падала с висячей ссылкой. Миграции переведены на
  безопасный паттерн пересоздания (новая таблица -> перенос данных ->
  удаление старой -> переименование, без переименования исходного имени);
  внешние ключи `sync_details` и `job_runs` остаются корректными. Для уже
  поврежденных установок добавлен автоматический ремонт при старте:
  `sync_details` пересоздается с корректной ссылкой (данные сохраняются,
  индексы восстанавливаются), остаток `sync_runs_legacy` удаляется, а если
  `sync_runs` отсутствовала - данные из legacy переносятся в новую таблицу.
  Тесты: tests/unit/test_init_db.py (воспроизведение поврежденной БД,
  ремонт, перенос из legacy, миграция jobs).
- Убрана описательная надпись под заголовком вкладки «MSSQL ↔ MySQL»
  (Этап 14, по запросу владельца): заголовок страницы оставлен без
  абзаца-описания режимов.

- Режим `lot_rk` на вкладке «MSSQL ↔ MySQL» (Этап 13, 2026-12-12) - перенос
  LotsRKSyncRun.java (src/java/Admin/DB/Sync/MSSQL): двустороннее слияние
  mySQL LotRK ↔ MSSQL ИзвещенияЗаказыНомераИзделий по ключу ID ↔ Код.
  Новые строки переносятся в обе стороны (Код/КодПартииЗаказаRQ/НомераИзделий/
  Количество ↔ ID/LotCode/Numbers/Count); расхождение Извещение ↔
  КодПартииИзвещенияRQ обновляется в mySQL вместе с Use ← Включить; новые
  строки mySQL обогащаются из таблицы Извещение (LotCode → Code:
  Name→Lot, Customer→Customer, Spc→Nomeklature) и получают значения по
  умолчанию (_Date, Use='0', Notice='', Извещение='0', Protokol_ID='0');
  при наличии контрольной таблицы synctablesrq пишутся Sync_Status=100,
  Duration, LastSync, Work=false. Имена таблиц, ключей и полей
  переопределяются через `lot_rk_options`; элементы `tables` поддерживают
  пару `{"source", "target"}`. Остановка в процессе, «остановка при
  ошибке», живой лог и журнал - как у остальных режимов. Сервис:
  `_run_lot_rk` в services/cross_sync.py; тесты: 6 unit-тестов lot_rk;
  docs/cross-sync.md. Исправлены синтаксические ошибки CrossSync.jsx
  (сломанные `mode`/`MODE_HINTS[mode]`), пересобран dist.
- Остановка синхронизации в процессе (Этап 12): кнопки «Остановить» в строке
  выполняющейся задачи на странице «Синхронизации», в панели состояния прогона
  на вкладке «Лог синхронизации» и в журнале прогонов. Реестр активных прогонов
  (services/sync_control.py) хранит threading.Event по каждому прогону; движок
  проверяет сигнал между строками и пакетами чтения/записи и корректно
  завершает прогон со статусом `stopped` (новое допустимое значение
  sync_runs.status, миграция CHECK-констрейнта выполняется автоматически).
  Перенесенные до остановки транзакции остаются. Эндпоинты:
  `GET /api/sync/runs/running`, `POST /api/sync/runs/{run_id}/stop`,
  `POST /api/cross-sync/runs/{run_id}/stop`. Подробно - docs/sync-control.md.
- Галочка «Остановить синхронизацию при ошибке» (Этап 12): опция задачи
  `options.stop_on_error` (шаг «Режим» мастера) и параметр запуска
  `POST /api/sync/tasks/{task_id}/run` с телом `{"stop_on_error": true|false}`
  прерывают прогон на первой ошибке строки (преобразование, NULL в ключе,
  запись) со статусом error и записью в error_log.
- Перекрестная синхронизация MSSQL ↔ MySQL (Этап 12) - отдельная вкладка
  «MSSQL ↔ MySQL» (`/cross-sync`) с переносом логики Java-проекта Main
  (src/java/Admin/DB/Sync): статусы таблиц по числу строк и проценту
  (target/source*100, >100.2 - перелив данных), режимы `addrows` (дозаливка
  строк с ключом больше максимума приемника, как AddRowIndex), `full`
  (очистка и перезаливка пакетами по 2000 строк, как FULL) и `upsert`;
  автосоздание отсутствующей таблицы приемника по структуре источника
  (как CreateTableIfNotExist); карта колонок по именам или явная; живой лог
  (WebSocket cross_log + REST after_seq) и журнал прогонов cross_sync_runs
  с очисткой; остановка в процессе, «остановка при ошибке», уведомления об
  ошибках в Rocket.Chat (категория cross_sync). Сервис services/cross_sync.py,
  API app/api/cross_sync.py, подробно - docs/cross-sync.md.
- Уведомления об ошибках в Rocket.Chat по типам (Этап 12) - реализация по
  образцу P_Mail_Server_console (mail_server/alerts.py): fire-and-forget
  очередь, дедупликация, лимит частоты, повторы, два режима доставки
  (Incoming Webhook Rocket.Chat или alert-сервер RoketBot POST
  {level, source, text} с X-Alert-Token), фильтрация по уровню
  (info/warning/error/critical, порог min_level) и категориям ошибок
  (sync, cross_sync, job, query, connection, system; 'all' или список).
  По умолчанию выключена: раздел «Rocket.Chat» на странице «Настройки»
  (галочка «Включить уведомления», кнопка «Проверить», счетчики доставки) или
  config.ini [alerts]. Настройки хранятся в app_settings служебной БД и
  действуют сразу во всех воркерах. Хук в audit.log_error пересылает все
  ошибки error_log. Сервис services/alerts.py, API app/api/alerts.py,
  подробно - docs/rocket-chat-alerts.md.
- Монитор ресурсов сервера (Этап 12, как в RoketBot): страница «Монитор
  ресурсов» (`/resources`) с индикаторами CPU/память/диск/процесс, SVG-
  графиками истории (без внешних библиотек) и информацией о хосте. Фоновый
  сбор services/resource_monitor.py раз в resource_monitor_interval_seconds
  (psutil опционален: без него /proc/meminfo + getloadavg, как в RoketBot),
  кольцевая история до resource_monitor_history_points точек,
  `GET /api/system/resources`. Разделы [alerts] и [resource_monitor] в
  config.ini (backend/config.ini.example); psutil добавлен в requirements.txt.
- Очистка журналов (Этап 12): страница «Журналы» - кнопки «Очистить журнал»
  (активная вкладка) и «Очистить все» с опцией «до даты»
  (`DELETE /api/logs/{operations,errors,logins,all}?before=YYYY-MM-DD`,
  роль admin, действие журналируется); страница «Синхронизации» и вкладка
  «Лог синхронизации» - кнопка «Очистить журнал» для журнала прогонов
  (`DELETE /api/sync/runs?sync_task_id=`, выполняющиеся прогоны сохраняются),
  удаление отдельного прогона (`DELETE /api/sync/runs/{run_id}`) и очистка
  живого лога прогона; вкладка «MSSQL ↔ MySQL» - очистка журнала cross-прогонов.
- Новые unit-тесты: остановка и stop-on-error (test_sync_control.py), интеграция
  Rocket.Chat и app_settings (test_alerts.py), перекрестная синхронизация
  (test_cross_sync.py), очистка журналов и монитор ресурсов
  (test_logs_clear_and_monitor.py).

- Мультивыбор таблиц при создании синхронизации: в мастере на шаге источника
  таблицы отмечаются чекбоксами сразу несколько (со быстрым фильтром по части
  имени, «выбрать все» и «снять выбор»). Для каждой выбранной таблицы создается
  отдельная задача - новый эндпоинт `POST /api/sync/tasks/batch`
  (services/sync_batch.py): ключи берутся из первичного ключа источника
  (без ключа в ключевых режимах задача переключается на replace), карта колонок
  строится автоматически по именам; при конфликте имен добавляется суффикс
  « #2», « #3». В пакетном режиме шаги «Ключи» и «Колонки» пропускаются,
  расписание создается для каждой задачи, есть опция «сразу запустить».
- Живой лог процессов синхронизации - отдельная вкладка «Лог синхронизации»
  (`/sync-logs`) с под-вкладкой на каждую задачу синхронизации. Строки приходят
  в реальном времени: WebSocket-события `sync_log` плюс инкрементальная
  дозагрузка REST `GET /api/sync/live-logs/{run_id}?after_seq=...` (история
  восстанавливается после обрыва соединения). Движок пишет строки по фазам
  прогона: запуск, источник/приемник, карта колонок, число строк, чтение
  индекса приемника, прогресс по пакетам, ошибки строк, завершение/сбой.
  Фильтры уровней info/warning/error/debug, поиск, автопрокрутка, переключение
  прогонов, кнопки «Очистить» и «Скачать .log»; в строке задачи на странице
  «Синхронизации» - кнопка «Живой лог». Хранилище: потокобезопасный кольцевой
  буфер до 4000 строк на прогон и 100 прогонов (services/sync_live_log.py),
  подробно - docs/sync-live-log.md.
- Поддержка файлов MDT (аналог dBase IV / DBF): расширение .mdt принимается
  наравне с .dbf - в папке подключения (каждый файл = таблица) и в режиме
  одиночного файла. Новая карточка «Открытие файла MDT» на странице «Файлы»
  с кнопкой «Выбрать файл...» (обозреватель файловой системы сервера в режиме
  файлов .mdt/.dbf), тестом и созданием подключения; дополнительно загрузка
  файла .mdt/.dbf с компьютера - новый эндпоинт `POST /api/files/dbf/upload`
  (services/dbf_upload.py) с лимитом размера и свободного места. Файл MDT
  работает как обычная DBF-таблица: SQL-запросы, грид, синхронизации.
- Выбор директории для файлов DBF: кнопка «Обзор...» у поля папки открывает
  встроенный обозреватель файловой системы СЕРВЕРА - переход по каталогам
  (двойной клик / «Открыть»), «Вверх», ручной ввод пути, список дисков на
  Windows; в режиме выбора файла видны только .dbf/.mdt. Новый эндпоинт
  `GET /api/files/browse`; inspect возвращает фактические имена файлов
  (включая .mdt) и список поддерживаемых расширений.
- Кнопка «Живой лог» в строке каждой задачи на странице «Синхронизации» -
  открывает вкладку живого лога этой задачи (`/sync-logs?task=<id>`).
- Автовыбор приемника при совпадении имени базы и таблицы: в мастере база
  приемника автоматически выбирается по совпадению с базой источника, таблица
  приемника - по совпадению имени (без учета регистра); в пакетном режиме
  совпадения подставляются для всех таблиц сразу с пометкой «авто» (ручной
  выбор в списке перекрывает авто). На сервере автовыбор применяется и к парам
  без указанной таблицы приемника; представления не совпадают.
- Быстрый фильтр по части имени таблицы в редакторе таблиц: поле поиска в
  дереве источников одним запросом подгружает все таблицы каждого подключения
  (`/connections/{id}/tree?include_columns=false`) и показывает совпадения по
  всем базам, сгруппированные по базам.

### Исправлено

- Ошибка `(1193, "Unknown system variable 'MAX_EXECUTION_TIME'")` при каждом
  SELECT в режиме SQL-запросов к MySQL: адаптер выполнял
  `SET SESSION MAX_EXECUTION_TIME` без проверки сервера, а переменная
  существует только в MySQL >= 5.7.8 (MariaDB ее не имеет). Теперь перед
  первым запросом сервер проверяется один раз (результат кешируется), и лимит
  времени ставится по-запросному подсказкой оптимизатора
  `/*+ MAX_EXECUTION_TIME(ms) */` сразу за SELECT - без изменения сессии
  (соединение пула больше не «залипает» с лимитом). На MariaDB и старых MySQL
  запрос выполняется без лимита вместо падения; для DML SET SESSION больше
  не выполняется вовсе (в MySQL max_execution_time действует только на
  SELECT). Исправлено также разрешение имени таблицы DBF с расширением
  («measure.mdt» раньше трактовалось как схема «measure» + таблица «mdt»).
- Мастер синхронизации отправлял таблицы с префиксом имени базы для папок
  SQLite («main.db.users») и MSSQL-подобных списков - синхронизация падала
  «Таблица не найдена». Префикс схемы теперь добавляется только когда это
  настоящая схема (dbo.users), а не имя базы, как и в API дерева подключений.

### Документация

- docs/sync-live-log.md: архитектура живого лога (WS + REST after_seq, буфер,
  фазы прогона), REST API, лимиты и компоненты; обновлены README,
  docs/user-guide.md (разделы 2, 6, 8: выбор папки, MDT, живой лог).
- docs/upgrade.md: раздел «Известные ошибки после обновления» - ошибка SQL
  1064 «near '\'» при фильтрах/поиске на MySQL означает, что сервер работает
  на коде старее v1.1.1 (фикс в коммите 550ab3a): порядок обновления и
  проверка версии через /api/health.

### Тесты

- Регрессия ошибки 1064 «near '\'» (issue #15) теперь покрыта на уровне
  провода: новый тест собирает count-запрос и фильтр «содержит» ровно по
  пути read_table() и прогоняет их через реальный Cursor.mogrify() PyMySQL
  (defer_connect, без сервера) - проверяется финальный текст запроса, который
  драйвер отправляет в MariaDB: литерал ESCAPE '\\' закрыт у каждой колонки,
  спецсимволы % _ \ поиска ушли в параметр экранированными, кавычки
  сбалансированы. Тест ловит откат фикса like_escape_clause() к одинарному
  бэкслешу (проверено: с buggy-версией падает, после восстановления зеленый).

## 1.2.1 - 2026-12-11

### Исправлено

- Синхронизация MySQL -> MySQL: колонки BIT (PyMySQL возвращает их как bytes)
  ломали преобразование значений - каждая строка падала ошибкой «Не удалось
  привести значение колонки к логическому», а в режиме replace приемник
  оставался пустым. `_to_bool` теперь понимает b'\\x00'/b'\\x01' (и многобайтовые
  BIT(N)), а индекс ключей приемника строится из значений, приведенных тем же
  convert_value, что и источник: раньше ключи и контрольные суммы одних и тех
  же строк не совпадали из-за разного представления (bytes против bool, int из
  YEAR против str) - строки не находили себя в приемнике.
- Режим track_changes (контрольная сумма) обновлял ВСЕ строки при каждом
  прогоне, если ключевая колонка стояла в карте не первой: приемник сканировался
  в порядке «ключи, затем остальные», а сумма источника считалась по порядку
  карты. Теперь обе стороны считают сумму по одинаковому порядку колонок.
- Планировщик каждые scheduler_resync секунд (по умолчанию 15) помечал ВСЕ
  идущие прогоны зависшими: «Прервано: сервер перезапущен во время прогона» -
  синхронизация большой таблицы MySQL «падала» на ровном месте, при этом
  поток продолжал работать, а задача могла получить второй параллельный
  прогон. Отмечать зависшие прогоны и запуски заданий теперь можно только при
  старте планировщика (recover_stale_runs), периодическая ресинхронизация
  их не трогает.
- Режим replace терял данные приемника при ошибке преобразования строки:
  DELETE фиксировался, а упавшие вставки пропускались. Теперь полная замена
  атомарна и в этом случае: любой сбой преобразования откатывает транзакцию
  целиком (как и ошибки SQL), приемник не изменяется.
- Прогон с упавшими строками завершался статусом «успех», хотя данные
  перенесены не полностью. Теперь статус прогона - error, если есть упавшие
  строки (сводка со счетчиками сохраняется в сообщении).
- Фоновый прогон, упавший с исключением вне run_sync (например, сбой записи
  в служебную БД), навсегда оставался running и блокировал задачу ошибкой
  409 «уже выполняется» до перезапуска сервера. Исключение фоновой задачи
  теперь логируется, а прогон помечается ошибкой автоматически
  (fail_sync_run_if_running); ошибка finish_sync_run не затирает исходную
  причину сбоя прогона.
- Пул соединений возвращал адаптер в пул с открытой транзакцией, если сбой
  происходил посреди пакета (соединение продолжало держать блокировки и
  устаревший снапшот REPEATABLE READ). При возврате в пул открытая транзакция
  откатывается; при неудаче отката соединение закрывается.
- Пробный прогон track_changes с автосозданием колонок падал ошибкой SQL:
  сканирование приемника читало колонки, которых еще нет. Теперь контрольная
  сумма считается по колонкам, уже существующим в приемнике.
- Тесты: BIT-значения (test_sync_convert.py), стабильность track_changes с
  ключом не первым в карте и атомарность replace при ошибке преобразования
  (test_sync_engine.py), страховка фонового прогона (test_sync_api.py),
  ресинхронизация не помечает живые прогоны и старт помечает зависшие
  (test_scheduler.py), fail_sync_run_if_running (test_sync_runs.py).
- Версия приложения 1.2.1 (config.py, pyproject.toml).

## 1.2.0 - 2026-12-11

### Добавлено

- Синхронизация баз целиком (P6.15): сравнение списков таблиц двух подключений,
  структурная синхронизация - автоматическое создание в приемнике таблиц,
  которых там нет (DDL строится по метаданным источника с маппингом типов
  приемника и переносом первичного ключа), и автоматическое создание задач
  синхронизации по каждой таблице с возможностью немедленного прогона.
  Новые эндпоинты POST /api/sync/database/plan (сравнение, без изменений) и
  POST /api/sync/database/apply (создание таблиц, задач, прогон, есть пробный
  прогон); на странице «Синхронизация данных» добавлена панель «Синхронизация
  баз целиком». Данные переносит штатный движок табличной синхронизации:
  журналы прогонов, детали по строкам, события WebSocket и планировщик работают
  без изменений. Таблицы без первичного ключа синхронизируются в режиме replace,
  представления не переносятся, для файлового DBF структурная синхронизация
  запрещена (формат не поддерживает CREATE TABLE).
- Тесты: tests/unit/test_sync_database.py (план, создание таблиц и задач,
  идемпотентность и переиспользование задач, пробный прогон, read_only
  приемник, замена режима на replace для таблиц без первичного ключа).

## 1.1.1 - 2026-12-11

### Исправлено

- Фильтры таблиц в редакторе и полнотекстовый поиск на MySQL/MariaDB падали
  с ошибкой SQL запроса (ERROR 1064). Слой диалектов записывал escape-символ
  LIKE как литерал `ESCAPE '\'`: в MySQL бэкслеш внутри строкового литерала
  экранирует следующий символ, литерал не закрывался и запрос не разбирался.
  `like_escape_clause()` стал диалект-зависимым: MySQL - `ESCAPE '\\'`,
  остальные СУБД (SQLite, MSSQL, Db2, Access) - без изменений. Затрагивало
  только операторы «содержит»/«начинается с» (по умолчанию в панели фильтров)
  и поиск; экранирование `%`, `_`, `\` в значениях сохранено.
- Регрессионные тесты: тест литерала ESCAPE для каждого диалекта
  (tests/unit/test_sql_dialect.py) и тест спецсимволов `%`, `_`, `\`
  в фильтрах и поиске на реальном SQLite (tests/unit/test_table_read.py).

### Документация

- docs/user-guide.md: в раздел «Таблицы» добавлено описание фильтров и
  поиска (операторы, регистр, автоэкранирование спецсимволов, параметризация).
- Версия приложения 1.1.1 (config.py, pyproject.toml).

## 1.1.0 - 2026-12-10

Этап 11: управление подключениями через интерфейс, файловые режимы «файл или
папка» и переключаемая тёмная тема. Все подключения работают одновременно,
синхронизация между любыми типами источников (в том числе между файлами
SQLite/Access внутри одной папки) - как и раньше.

### Добавлено

- P11.4: страница «Настройки» - управление всеми подключениями через
  интерфейс (создание, изменение, удаление, проверка связи) без Swagger:
  серверные СУБД (MySQL, MSSQL, Db2 - можно несколько серверов каждого типа),
  SQLite, Microsoft Access и DBF. Форма подстраивается под тип источника,
  поддержаны read_only и min_role; управление доступно админу, просмотр -
  по ролям.
- P11.1: SQLite - режим «папка»: в params.folder_path указывается каталог,
  каждый файл БД (.db, .sqlite, .sqlite3, .db3) ATTACH-ится как отдельная
  база и показывается в дереве как база данных.
  Новые файлы подхватываются без переподключения, SQL работает с
  квалифицированными именами "файл"."таблица", запись попадает в файл на диске.
- P11.3: MDB - режим «папка»: файлы .mdb/.accdb из каталога показываются как
  базы; чтение через зеркало в памяти (mdbtools - Linux, pyodbc - Windows),
  режим папки доступен только для чтения - для записи подключите отдельный файл.
- P11.5: тёмная тема интерфейса (Bootstrap 5.3 Color Modes, data-bs-theme) -
  включена по умолчанию, переключается кнопкой в шапке и на странице
  «Настройки», выбор сохраняется в браузере. Адаптированы грид (переменные
  --ag-*), SQL-редактор CodeMirror, скроллбары и все страницы.
- Тесты новых режимов: tests/unit/test_folder_sources.py - 8 юнит-тестов
  (SQLite-папка на адаптере и API, DBF-файл, MDB-папка, валидация параметров).

### Изменено

- P11.2: DBF - подключение принимает не только папку, но и путь к отдельному
  файлу .dbf (в списке таблиц - одна таблица).
- Валидация подключений: sqlite и mdb требуют файл или папку, dbf - файл или
  папку .dbf; понятные ошибки 400 вместо отложенного отказа адаптера.
- Светло-фиксированные классы (bg-light, bg-white, text-bg-light) заменены на
  адаптивные (bg-body-tertiary, bg-body, text-bg-secondary) по всему UI.
- Метки «таб»/«вид» в дереве подключений получили место по ширине (tree.css).

### Документация

- README.md: новые режимы источников, страница «Настройки», тёмная тема.
- docs/user-guide.md: раздел «Подключения» переписан под страницу «Настройки»,
  таблица типов источников дополнена режимами «файл или папка», описан
  переключатель темы.
- PLAN.md: этап 11 (P11.1-P11.5) отмечен выполненным.
- Версия приложения 1.1.0 (config.py, pyproject.toml).

## 1.0.1 - 2026-12-10

### Исправлено

- Сервер при старте сообщал «Фронтенд не собран»: каталог frontend/dist
  исключался .gitignore и после клонирования репозитория отсутствовал,
  поэтому запустить web-интерфейс без Node.js было невозможно.

### Изменено

- Собранная статика web-интерфейса (frontend/dist, Vite-сборка React) включена
  в состав репозитория - по образцу web-консоли RocketBot (static/): приложение
  устанавливается и запускается только на Python, web-интерфейс стартует вместе
  с сервером (`python run.py` / exe), Node.js не требуется.
- Dockerfile: убран этап сборки Node.js - статика копируется в образ из
  репозитория; образ собирается и работает только на Python.
- release.yml (job exe): убраны setup-node и шаг сборки фронтенда -
  frontend-dist копируется рядом с exe из репозитория.
- .gitignore: frontend/dist больше не исключается (node_modules остается
  вне репозитория).
- Заглушка «/» при отсутствии статики подсказывает обновить рабочую копию
  (git pull) или задать static_dir в config.ini / переменную STATIC_DIR.

### Документация

- README.md: установка «без Docker» без шага npm-сборки, сборка exe без
  Node.js (frontend-dist из репозитория), правило коммита frontend/dist при
  разработке UI.
- docs/upgrade.md: обновление версии без пересборки статики.
- Версия приложения 1.0.1 (config.py, pyproject.toml).

## 1.0.0 - 2026-12-09

Первый релиз (Этап 10: Документация и выпуск 1.0). Все этапы плана 0-10 выполнены,
критерии готовности закрыты: тесты в CI (покрытие пакета app - 86%, гейт 70%),
нагрузочные и stability-тесты пройдены, релиз собран и документирован.

### Добавлено (Этап 10)

- P10.1: README переработан для релиза - установка через Docker и без Docker
  (venv + pip + сборка статики), сборка exe через PyInstaller, запуск без
  параметров (config.ini), настройка config.ini/.env с таблицей переменных
  и генерацией ключей безопасности, описание архитектуры, первые шаги,
  сводка документации.
- P10.2: docs/user-guide.md - руководство по всем режимам: вход и роли,
  подключения (MySQL, MSSQL, SQLite, Db2, .dbf, .mdb), таблицы, SQL-запросы
  и сценарии, файловые источники, задания по расписанию, синхронизации,
  журналы и дашборд, REST API/OpenAPI, типовые сценарии.
- P10.3: OpenAPI-документация API (автогенерация FastAPI): Swagger UI /docs,
  ReDoc /redoc, схема /openapi.json; ссылки добавлены в README и user-guide.
- P10.4: docs/upgrade.md - обновление версий для установки из репозитория,
  Docker и exe; резервное копирование служебной БД (в том числе горячая копия
  через sqlite3 .backup), восстановление после сбоя, откат версии, чек-лист
  обновления.
- P10.5: версия 1.0.0 (config.py, pyproject.toml); workflow release.yml -
  сборка docker-образа и exe (PyInstaller, windows-latest) по тегу v*,
  публикация GitHub Release с артефактами; backend/sqlweb.spec.
- P10.6: финальная сверка - все пункты PLAN.md отмечены, issues этапов
  закрыты, статусы в Projects переведены в Done.

### Закрытие этапа 9 (дополнение к 1.6)

- P9.4: расширенный soak-прогон scripts/soak_test.py на реальном сервере
  (20 минут, 10 клиентов, WebSocket-keepalive, замер RSS каждые 30 с) -
  вердикт PASS; дымовой прогон 60 с в CI - PASS. Полный суточный перегон
  24 ч заменен расширенным по решению владельца проекта; повторный суточный
  перегон рекомендуется как пост-релизная проверка (docs/testing.md).

## 1.6 - 2026-12-09

### Этап 9 (Тестирование и стабилизация)

- P9.1: юнит-тесты слоя диалектов и маппинга типов (tests/unit/test_sql_dialect.py):
  экранирование идентификаторов для MySQL/MSSQL/Db2/SQLite/mdb, плейсхолдеры,
  LIKE-фильтры (isnull/notnull/сравнения/contains/starts), сортировка и
  постраничные LIMIT/OFFSET для каждого диалекта, COUNT-запросы. Покрытие
  app/services/sql_dialect.py 72% -> 96%, покрытие пакета app - 86%
  (критерий этапа: не меньше 70%, в CI стоит гейт --cov-fail-under=70).
- P9.2: интеграционные тесты без Docker: SQLite-файл (метаданные, транзакции,
  read_only) и полный путь синхронизации SQLite -> SQLite (replace, upsert);
  файловые источники .dbf: синхронизация папки .dbf -> SQLite (cp1251), импорт
  в staging с cp866 без искажения кириллицы, запись через адаптер; .mdb -
  через mdbtools с понятным пропуском, полный сценарий Windows/ODBC остался
  в unit-тестах с заглушкой драйвера. Docker-тесты MySQL/MSSQL/Db2 включаются
  переменными TEST_*_HOST (без них пропуск с причиной).
- P9.3: многопользовательский тест реального сервера (tests/load/): поднимается
  uvicorn-процесс со служебной БД во временном каталоге; три роли с JWT-токенами
  (admin/editor/viewer) работают параллельно, три WebSocket-клиента получают
  события job_started/job_finished ручного запуска задания.
- P9.4 (частично): stability-тесты на реальном сервере - повреждение файла
  источника дает структурированную ошибку при живом сервере, прогон
  синхронизации с неисправным источником записывается со статусом error,
  восстановление файла и пула возвращает рабочее состояние, перезапуск под
  нагрузкой сохраняет данные; скрипт суточного перегона scripts/soak_test.py
  (по умолчанию 24 часа: смешанная нагрузка, WebSocket-keepalive, замер RSS
  каждые 30 с, критерии PASS: ошибки <= 1%, рост RSS <= 20 МБ/час, без
  бесконечных переподключений; дымовой прогон 60 с выполняется в CI).
  Сам перегон 24 часа - перед закрытием этапа.
- P9.5: нагрузочный тест 12 клиентов x 40 запросов смешанного профиля:
  480 запросов, 0 ошибок, p50 = 17 мс, p95 = 64 мс, max = 77 мс (~470 rps);
  отчет tests/load/reports/load_report.json, критерий теста: ноль ошибок
  и p95 < 1000 мс.
- P9.6: исправленные дефекты: (1) sqlite-адаптер не принимал параметры типов
  Decimal/date/datetime - синхронизация из NUMERIC/DATETIME СУБД падала
  (зарегистрированы адаптеры привязки); (2) escape_like повторно экранировал
  вставленные бэкслеши - LIKE-поиск с "\" в фрагменте не работал корректно
  (экранирование одним проходом). Повторный полный прогон: ruff, black,
  юнит + интеграционные + нагрузочные тесты - без ошибок. CI расширен:
  гейт покрытия 70%, отдельное задание тестов на реальном сервере, дымовой
  прогон суточного перегона; документация тестирования docs/testing.md.

## 1.5 - 2026-12-09

### Изменения плана (PLAN.md v1.5)

- В config.ini появился раздел [security] с ключами безопасности и параметрами
  авторизации: secret_key (подпись JWT) и fernet_key (шифрование паролей
  подключений) должны быть разными; admin_initial_password (пароль
  администратора admin, создаваемого при первом старте с пустой таблицей
  users); auth_required (отключать только для локальной разработки и тестов);
  access_token_minutes и refresh_token_days (сроки жизни токенов). В [server]
  добавлены ssl_certfile и ssl_keyfile (HTTPS, P8.5). Приоритет параметров
  прежний: окружение -> config.ini -> .env.

### Этап 8 (Безопасность и доступ)

- P8.1: авторизация по логину и паролю. Пароли хранятся в bcrypt-хэшах; при
  первом старте с пустой таблицей users создается администратор admin
  (пароль из config.ini, сменить при первом входе). Выдаются два JWT-токена:
  access (30 минут) и refresh (7 дней); refresh хранится в служебной БД
  (auth_sessions, SHA-256 хэш) и отзывается при выходе, смене пароля и
  блокировке пользователя; POST /api/auth/refresh выполняет ротацию
  (повторное использование отклоняется). Все /api-эндпоинты, кроме
  /api/health, /api/auth/login и /api/auth/refresh, требуют вход (401 без
  корректного Authorization: Bearer). WebSocket /ws/events принимает токен
  параметром ?token=..., без него соединение отклоняется (4401).
  UI: страница /login, восстановление сессии, автоматическое обновление
  пары токенов при 401 и редирект на страницу входа, кнопка "Выйти".
- P8.2: роли admin, editor, viewer проверяются на каждом эндпоинте
  (промежуточный слой - вход 401, зависимости - старшинство роли 403).
  Гранулярность: подключения и пользователи - admin; редактирование таблиц,
  задания, синхронизации, импорт файлов - editor; просмотр и SELECT -
  viewer (SQL-уровень дополнительно ограничивает classify_sql_access,
  P3.4). Ротация журналов - admin. Добавлено управление пользователями
  /api/users (admin): список, создание, смена роли/блокировка/пароль,
  удаление; защита последнего активного администратора и от запретов
  удаления себя. Смена собственного пароля - POST /api/auth/password.
- P8.3: ключи разделены и проверяются при старте: предупреждение в журнал,
  если secret_key и fernet_key совпадают или в production используются
  стандартные значения. Подробности и генерация ключей - docs/security.md.
- P8.4: защита от SQL-инъекций. Аудит всех путей выполнения SQL: значения
  фильтров/ключей всегда параметрами, идентификаторы - через whitelist
  метаданных и quote_ident по диалекту. Доработки: имя архивной таблицы
  ротации строится только из месяца, проверенного по формату YYYY-MM;
  задания планировщика проходят проверку UPDATE/DELETE без WHERE как в
  режиме запросов (подтверждение confirm_no_where в payload задания и
  чекбокс в форме задания); quote_ident для mdb приведен к скобкам [...]
  как у MSSQL. Отчет по местам интерполяции проверенных идентификаторов -
  в описании задачи этапа.
- P8.5: HTTPS. Сертификаты задаются в config.ini ([server]
  ssl_certfile/ssl_keyfile): python run.py запускает uvicorn с TLS, gunicorn
  (UvicornWorker) подхватывает те же параметры; альтернатива - TLS-
  терминация reverse proxy (пример nginx и самоподписанный сертификат -
  docs/security.md).
- P8.6: права видимости подключений по ролям. У подключения появился
  min_role (viewer/editor/admin, миграция служебной БД добавляет колонку
  автоматически). /api/connections возвращает только видимые подключения;
  обращение к скрытому подключению возвращает 404 - как несуществующее.
  Значение задается при создании и обновлении подключения (admin).
- P8.7: аудит и журнал входов. operation_log теперь всегда пишет
  пользователя из JWT-токена; события входа/выхода/обновления сессии и
  неудачных входов пишутся в login_log (кто, когда, IP, User-Agent).
  Просмотр: GET /api/logs/logins с фильтрами (пользователь, событие,
  период) и пагинацией, CSV-экспорт GET /api/logs/logins/export, вкладка
  "Входы" на странице Журналы в UI.
- Тесты этапа: tests/unit/test_auth_security.py - вход/сессии/выход, роли и
  запреты по ролям, защита последнего администратора, разделение ключей,
  валидация месяца архивов и квотинг mdb, WHERE-подтверждение в заданиях,
  видимость подключений по ролям, журнал входов. Полный прогон: 259 passed.

## 1.4 - 2026-12-09

### Изменения плана (PLAN.md v1.4)

- В config.ini появился раздел [logs]: logs_enabled, logs_rotation_interval_seconds,
  logs_retention_months (срок хранения записей журналов), logs_archive_retention_months
  (срок хранения архивов) и logs_max_db_size_mb (лимит размера служебной БД, 0 - без
  ограничения). Приоритет параметров прежний: окружение -> config.ini -> .env.

### Этап 7 (Логирование и мониторинг)

- P7.1: единый сервис журналирования дополнен операциями управления подключениями
  (connection_create, connection_update, connection_delete, connection_test для
  сохраненных и несохраненных подключений); операции всех модулей (запросы, таблицы,
  файлы, задания, синхронизации) пишутся в operation_log с пользователем, объектом,
  числом затронутых строк, длительностью и статусом.
- P7.2: error_log дополнен записями о недоступности серверов БД от фонового
  мониторинга (source=monitor, коды server_down/server_check_failed) и о
  необработанных исключениях REST API (source=api, код internal_error) с методом,
  путем, стеком и контекстом; у log_operation появился параметр status.
- P7.3: GET /api/dashboard - агрегированные метрики одним ответом: последние статусы
  всех серверов БД, среднее и максимальное время доступа по каждому подключению
  (за 24 часа и всего), статистика заданий и их прогонов, статистика задач и прогонов
  синхронизаций (включая среднюю длительность), последние ошибки error_log и сводка
  операций за сутки по типам. Дашборд в UI переработан: карточки сводки, статусы
  серверов, время доступа, топ действий и последние ошибки, автообновление 30 с.
- P7.4: REST /api/logs/operations и /api/logs/errors с фильтрами по пользователю,
  подключению, типу действия (для операций - еще и по статусу), источнику ошибок и
  периоду (date_from/date_to), с пагинацией (items + total); GET /api/logs/meta -
  значения для выпадающих списков фильтров. Страница "Журналы" в UI: вкладки
  Операции/Ошибки, фильтры, пагинация, модальное окно ошибки со стеком и контекстом.
- P7.5: CSV-экспорт журналов с теми же фильтрами (GET /api/logs/operations/export,
  GET /api/logs/errors/export, UTF-8 с BOM, до 50000 строк) и кнопкой "Экспорт CSV"
  на странице журналов.
- P7.6: ротация журналов (operation_log, error_log, query_history, ws_events,
  access_metrics, server_status) по месяцам: записи старше logs_retention_months
  переносятся в архивные таблицы <table>_YYYYMM, архивы старше
  logs_archive_retention_months удаляются; при превышении logs_max_db_size_mb
  сначала удаляются самые старые архивы, затем старейшие месяцы самих журналов,
  после чего выполняется VACUUM. Фоновая служба LogRotationService (интервал
  logs_rotation_interval_seconds) и ручной запуск POST /api/logs/rotate и кнопкой
  "Ротация журналов" в UI.

## 1.3 - 2026-12-09

### Изменения плана (PLAN.md v1.3)

- Таблица sync_tasks получила колонку options (JSON: batch_size, change_detection, mod_column),
  таблица sync_runs - колонку message; для существующих служебных БД применяется автоматическая
  миграция ALTER TABLE при старте (init_db).
- source и target в sync_tasks хранятся как JSON
  {"connection_id", "database", "table"} - это надмножество прежнего формата "connection_id:schema.table".
- Расписание синхронизаций реализуется через задания планировщика типа sync
  (payload.sync_task_id), а не отдельными полями sync_tasks.

### Этап 6 (Синхронизация данных)

- P6.1: CRUD задач синхронизации (REST /api/sync/tasks, сервис sync_tasks), точки
  source/target с подключением, базой и таблицей, ключи, карта колонок, параметры
  (batch_size, change_detection, mod_column); выполнение по расписанию - через
  задания типа sync (job_runner вызывает движок, сводка пишется в job_runs).
- P6.2: сравнение структур таблиц источник -> приемник (POST /api/sync/compare):
  карта колонок, недостающие колонки, различия типов, проблемы ключей, признак can_sync.
- P6.3: автосоздание недостающих колонок приемника ALTER TABLE ADD COLUMN с маппингом
  типов между СУБД (sqlite, mysql, mssql, db2; для dbf - понятная ошибка формата).
- P6.4: режим replace - удаление и вставка всех строк в одной транзакции, сбой
  откатывает приемник целиком.
- P6.5: режим upsert - обновление существующих строк по ключу, вставка отсутствующих;
  строки с NULL в ключе и строки с ошибкой записи не роняют прогон, а пишутся в журнал.
- P6.6: режим insert_missing - вставка только строк, отсутствующих в приемнике по ключу.
- P6.7: режим track_changes - поиск изменений по контрольной сумме строки или колонке
  модификации (updated_at/версия), журнал изменений по строкам с перечнем измененных
  колонок, предупреждения о строках, отсутствующих в источнике.
- P6.8: преобразование значений между СУБД: NULL, даты и время (включая ISO-текст),
  логические значения, числа и Decimal (для sqlite), BLOB и текст, кодировки
  (dbf декодируется адаптером, BLOB в текст - через utf-8).
- P6.9: пакетная обработка: чтение источника и запись приемника страницами по
  batch_size (настраивается, 1-5000), сбой пакета изолируется построчным повтором,
  события sync_progress с прогрессом рассылаются по WebSocket.
- P6.10: журнал прогонов sync_runs (статус running/ok/error/dry_run, статистика,
  сообщение) и детальный журнал sync_details по каждой строке и операции с фильтрами
  по уровню и действию; факт прогона пишется в operation_log, ошибки - в error_log.
- P6.11: мастер синхронизации в UI: источник -> приемник -> режим -> ключи -> колонки
  (с отчетом сравнения структур) -> расписание; страница "Синхронизации" со списком
  задач, переключателем включения и связкой с заданиями планировщика.
- P6.12: журнал прогонов в UI со статистикой (вставлено, обновлено, удалено, без
  изменений, ошибок), детальный просмотр прогона с журналом по строкам и фильтрами.
- P6.13: пробный прогон (POST /api/sync/tasks/{id}/dry-run): отчет о планируемых
  изменениях (будут вставлены/обновлены/удалены, будут созданы колонки, образцы строк)
  без записи в приемник.
- P6.14: тесты всех режимов на матрице пар: SQLite -> SQLite и DBF -> SQLite в
  unit-тестах (31 тест конвертации, 20 задач и журнала, 21 движка, 9 API),
  MySQL/MSSQL/Db2 -> SQLite в интеграционных тестах на Docker-контейнерах.

## 1.2 - 2026-12-09

### Изменения плана (PLAN.md v1.2)

- Рантайм без Node.js: собранная статика фронтенда раздается самим Python-сервером (FastAPI,
  StaticFiles); nginx-контейнер и отдельный сервис фронтенда убраны из docker-compose;
  Node.js остается только инструментом сборки UI (новая задача P5.11).
- Запуск сервера без параметров командной строки: настройки в config.ini в директории
  исполняемого файла с автосозданием при первом старте, запуск run.py, gunicorn без
  аргументов через wsgi_app (новая задача P5.12).
- Исправлены отметки P5.1-P5.6 в PLAN.md и issue #6: задачи были выполнены ранее,
  но чекбоксы оставались незакрытыми.

### Этап 5 (Планировщик заданий)

- P5.7: UI журнала запусков, ручной запуск задания (POST /api/jobs/{id}/run, 202/409),
  включение и выключение задания переключателем.
- P5.8: список ближайших запусков по всем включенным заданиям (GET /api/jobs/next-runs)
  и панель в UI.
- P5.9: WebSocket-уведомления о запуске, завершении и ошибках заданий: таблица ws_events,
  публикация событий любым воркером и мост рассылки каждому воркеру - уведомления
  работают при любом числе процессов gunicorn.
- P5.10: ошибки заданий пишутся в error_log (source jobs.run), факт запуска - в
  operation_log (action job_run) с пользователем scheduler или именем ручного запуска.
- P5.11: единый образ сервера (Node.js только на этапе сборки), FastAPI раздает и API,
  и фронтенд; nginx-контейнер удален.
- P5.12: запуск без параметров командной строки: run.py, config.ini рядом с
  исполняемым файлом (пример backend/config.ini.example), gunicorn без аргументов.

## 1.0 - 2026-12-07

- Утвержден исходный план разработки (PLAN.md v1.0), созданы issues этапов.
