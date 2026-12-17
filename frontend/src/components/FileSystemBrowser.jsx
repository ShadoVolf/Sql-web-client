import { useCallback, useEffect, useState } from 'react';

import { browseFileSystem } from '../api/files.js';

// Модальный обозреватель файловой системы СЕРВЕРА.
// mode: 'folders' - выбор папки (с .dbf/.mdt файлами);
// mode: 'dbf_files' - выбор конкретного файла .dbf/.mdt (аналог dBase IV);
// mode: 'sqlite_files' - выбор файла БД SQLite или папки (Этап 22);
// mode: 'qcc_files' - выбор файла .qcc контроля качества кристаллов (QCC-просмотр).
// Пустой путь - список корней (/ или диски Windows).
// onSelect(path, isDir): Этап 24 - вместе с путем передается признак папки,
// чтобы вызывающий код (например, настройки SQLite) понимал, выбран файл или
// каталог, и не пытался создать БД поверх существующей папки.

const FILE_EXTENSIONS_BY_MODE = {
  dbf_files: ['.dbf', '.mdt'],
  sqlite_files: ['.db', '.sqlite', '.sqlite3', '.db3'],
  qcc_files: ['.qcc'],
};

function fileExtensionLabel(mode) {
  if (mode === 'sqlite_files') return '.db / .sqlite / .sqlite3 / .db3';
  if (mode === 'qcc_files') return '.qcc';
  return '.dbf / .mdt';
}

export default function FileSystemBrowser({ open, mode, title, onCancel, onSelect }) {
  const [path, setPath] = useState('');
  const [pathInput, setPathInput] = useState('');
  const [parent, setParent] = useState(null);
  const [roots, setRoots] = useState([]);
  const [entries, setEntries] = useState([]);
  const [selected, setSelected] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);

  const load = useCallback(
    async (targetPath) => {
      setLoading(true);
      setError(null);
      try {
        const data = await browseFileSystem(targetPath, mode);
        setPath(data.path || '');
        setPathInput(data.path || '');
        setParent(data.parent || null);
        setRoots(data.roots || []);
        setEntries(data.entries || []);
        setSelected(null);
      } catch (err) {
        const message =
          err?.response?.data?.error?.message || err.message || 'Не удалось открыть путь';
        setError(message);
      } finally {
        setLoading(false);
      }
    },
    [mode]
  );

  useEffect(() => {
    if (open) {
      setSelected(null);
      load('');
    }
  }, [open, load]);

  if (!open) return null;

  const isFileMode = mode === 'dbf_files' || mode === 'sqlite_files' || mode === 'qcc_files';
  const fileExtensions = FILE_EXTENSIONS_BY_MODE[mode] || [];

  function choose(entry) {
    if (entry.is_dir) {
      load(entry.path);
    } else {
      setSelected(entry);
      setPathInput(entry.path);
    }
  }

  function confirmPath() {
    // В режиме файла: сначала проверим, нет ли выбранного файла; в режиме папки
    // подтверждаем текущий путь как есть. Второй аргумент onSelect - признак
    // папки (Этап 24): путь без расширения БД в режиме файла - это папка.
    if (selected && isFileMode && selected.path === pathInput.trim()) {
      onSelect(selected.path, false);
      return;
    }
    if (!pathInput.trim()) return;
    if (isFileMode && fileExtensions.some((ext) => pathInput.trim().toLowerCase().endsWith(ext))) {
      onSelect(pathInput.trim(), false);
      return;
    }
    // Проверяем путь запросом и выбираем
    load(pathInput.trim());
    if (!isFileMode) {
      onSelect(pathInput.trim(), true);
    }
  }

  return (
    <div className="modal d-block" tabIndex={-1} role="dialog" style={{ zIndex: 1055 }}>
      <div className="modal-dialog modal-lg modal-dialog-scrollable">
        <div className="modal-content">
          <div className="modal-header py-2">
            <h5 className="modal-title h6 mb-0">{title}</h5>
            <button type="button" className="btn-close" onClick={onCancel} aria-label="Закрыть" />
          </div>
          <div className="modal-body p-2">
            <div className="d-flex gap-2 mb-2">
              <input
                type="text"
                className="form-control form-control-sm font-monospace"
                placeholder="/data/dbf"
                value={pathInput}
                onChange={(e) => setPathInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') {
                    e.preventDefault();
                    confirmPath();
                  }
                }}
              />
              <button
                type="button"
                className="btn btn-sm btn-outline-secondary text-nowrap"
                disabled={loading || !pathInput.trim()}
                onClick={confirmPath}
              >
                Перейти
              </button>
            </div>
            <div className="d-flex align-items-center gap-2 mb-2 small text-muted">
              <span className="font-monospace">{path || '(корень файловой системы)'}</span>
              {parent && (
                <button
                  type="button"
                  className="btn btn-sm btn-outline-secondary py-0"
                  onClick={() => load(parent)}
                >
                  Вверх
                </button>
              )}
              {!parent && path && (
                <button
                  type="button"
                  className="btn btn-sm btn-outline-secondary py-0"
                  onClick={() => load('')}
                >
                  К корням
                </button>
              )}
            </div>
            {error && <div className="alert alert-danger py-1 small mb-2">{error}</div>}
            {loading ? (
              <div className="text-center text-muted small py-4">Загрузка...</div>
            ) : (
              <div className="border rounded overflow-auto" style={{ maxHeight: 340 }}>
                {path === '' ? (
                  <ul className="list-group list-group-flush">
                    {roots.map((root) => (
                      <li key={root.path} className="list-group-item py-1">
                        <button
                          type="button"
                          className="btn btn-sm btn-link p-0 font-monospace"
                          onClick={() => load(root.path)}
                        >
                          {root.name}
                        </button>
                      </li>
                    ))}
                  </ul>
                ) : (
                  <ul className="list-group list-group-flush">
                    {entries.length === 0 && (
                      <li className="list-group-item py-2 small text-muted">
                        {isFileMode
                          ? `В каталоге нет файлов ${fileExtensionLabel(mode)}`
                          : 'Подкаталогов нет'}
                      </li>
                    )}
                    {entries.map((entry) => (
                      <li
                        key={entry.path}
                        className={
                          'list-group-item py-1 d-flex justify-content-between align-items-center' +
                          (selected?.path === entry.path ? ' active' : '')
                        }
                      >
                        <button
                          type="button"
                          className={
                            'btn btn-sm p-0 font-monospace text-start' +
                            (selected?.path === entry.path ? ' text-white' : '')
                          }
                          onDoubleClick={() => choose(entry)}
                          onClick={() => choose(entry)}
                        >
                          {entry.is_dir ? '[DIR] ' : ''}
                          {entry.name}
                        </button>
                        {entry.is_dir && (
                          <button
                            type="button"
                            className="btn btn-sm btn-outline-secondary py-0"
                            onClick={() => load(entry.path)}
                          >
                            Открыть
                          </button>
                        )}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            )}
          </div>
          <div className="modal-footer py-2">
            <button type="button" className="btn btn-sm btn-outline-secondary" onClick={onCancel}>
              Отмена
            </button>
            <button
              type="button"
              className="btn btn-sm btn-primary"
              disabled={loading}
              onClick={() => {
                if (isFileMode && selected) {
                  onSelect(selected.path, false);
                } else if (path) {
                  // Ничего не выбрано в режиме файла: текущий путь - это открытый
                  // каталог, передаем его вместе с признаком папки (Этап 24)
                  onSelect(path, true);
                } else {
                  onCancel();
                }
              }}
            >
              {isFileMode ? (selected ? 'Выбрать файл' : 'Выбрать эту папку') : 'Выбрать эту папку'}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
