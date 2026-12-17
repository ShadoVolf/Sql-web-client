import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { readBlobCell, writeBlobCell } from '../api/tables.js';

// Редактор BLOB-поля (Этап 36, задача 2). Открывается кнопкой «Открыть»
// в ячейке BLOB-колонки таблицы. Содержимое ячейки не грузится вместе со
// страницей строк (заглушка __blob__ / __blob_null__) - редактор читает
// его точечным запросом и позволяет:
//   - посмотреть содержимое в выбранном представлении;
//   - загрузить файл любого типа с компьютера (по умолчанию тип BIN);
//   - ввести текст руками (представление «Текст») или отредактировать
//     загруженный текст;
//   - записать значение (bytes или NULL) обратно в ячейку.
//
// Представления (тип выбирает пользователь, автоматически - только
// подсказка по содержимому):
//   BIN    - hex-дамп и строковый вид, редактирование не поддерживается
//   Текст  - UTF-8 текст (декодирование с заменой непечатаемых), можно
//            править и сохранять
//   Рисунок - PNG/JPEG/GIF/WebP/BMP/ICO - превью через object URL
//   Python - как Текст, но с моноширинным шрифтом (скрипт)
//   JS     - как Текст, моноширинный (скрипт)
//   PDF    - встроенный просмотр через <iframe> (браузерный плагин PDF)

const VIEW_TYPES = [
  { value: 'bin', label: 'BIN (двоичный)' },
  { value: 'text', label: 'Текст (UTF-8)' },
  { value: 'image', label: 'Рисунок (PNG/JPEG/GIF/WebP/BMP/ICO)' },
  { value: 'python', label: 'Python-скрипт' },
  { value: 'javascript', label: 'Java-скрипт (JS)' },
  { value: 'pdf', label: 'PDF-документ' },
];

// Подсказка представления по первым байтам содержимого (магические числа
// и сигнатуры текстовых форматов). Это только предвыбор - пользователь
// может переключить тип вручную.
function detectView(bytes) {
  if (!bytes || bytes.length === 0) return 'bin';
  const head = bytes.subarray(0, 16);
  const startsWith = (...arr) => arr.every((b, i) => head[i] === b);
  if (startsWith(0x89, 0x50, 0x4e, 0x47)) return 'image'; // PNG
  if (startsWith(0xff, 0xd8, 0xff)) return 'image'; // JPEG
  if (startsWith(0x47, 0x49, 0x46, 0x38)) return 'image'; // GIF
  if (startsWith(0x42, 0x4d)) return 'image'; // BMP
  if (head[0] === 0x00 && head[1] === 0x00 && head[2] === 0x01) return 'image'; // ICO (00 00 01 00)
  if (startsWith(0x25, 0x50, 0x44, 0x46)) return 'pdf'; // %PDF
  if (startsWith(0x52, 0x49, 0x46, 0x46)) return 'image'; // WebP (RIFF....WEBP)
  if (head.length >= 12 && head[8] === 0x57 && head[9] === 0x45 && head[10] === 0x42 && head[11] === 0x50) {
    return 'image'; // WEBP
  }
  // Python/JS: текст начинается с типичных маркеров
  const asText = new TextDecoder('utf-8', { fatal: false }).decode(bytes.subarray(0, 512));
  if (/^\s*(#!.*python|def |class |import |from )/m.test(asText)) return 'python';
  if (
    /^\s*(\/\/|\/\*|function |const |let |var |async |import |export |=>)/m.test(asText)
  ) {
    return 'javascript';
  }
  // печатаемый UTF-8 без управляющих символов - текст
  let printable = 0;
  for (const ch of asText) {
    const code = ch.codePointAt(0);
    if (code === 9 || code === 10 || code === 13 || (code >= 32 && code !== 127)) printable += 1;
  }
  if (asText.length > 0 && printable / asText.length > 0.9) return 'text';
  return 'bin';
}

function formatBytes(size) {
  if (size < 1024) return size + ' Б';
  if (size < 1024 * 1024) return (size / 1024).toFixed(1) + ' КБ';
  return (size / (1024 * 1024)).toFixed(2) + ' МБ';
}

function toHexDump(bytes) {
  const lines = [];
  const limit = Math.min(bytes.length, 4096); // не раздуваем DOM гигантским дампом
  for (let offset = 0; offset < limit; offset += 16) {
    const chunk = bytes.subarray(offset, Math.min(offset + 16, limit));
    const hex = [...chunk].map((b) => b.toString(16).padStart(2, '0')).join(' ');
    const ascii = [...chunk]
      .map((b) => (b >= 32 && b < 127 ? String.fromCharCode(b) : '.'))
      .join('');
    lines.push(
      offset.toString(16).padStart(8, '0') + '  ' + hex.padEnd(47) + '  ' + ascii
    );
  }
  if (bytes.length > limit) {
    lines.push('... показаны первые ' + formatBytes(limit) + ' из ' + formatBytes(bytes.length));
  }
  return lines.join('\n');
}

const TEXT_LIMIT = 2 * 1024 * 1024; // 2 МБ текста в textarea достаточно всем

function bytesToText(bytes) {
  return new TextDecoder('utf-8', { fatal: false }).decode(bytes);
}

function textToBytes(text) {
  return new TextEncoder().encode(text);
}

export default function BlobEditorDialog({
  open,
  onClose,
  connectionId,
  database,
  table,
  column,
  row,
  primaryKey,
  columns,
  readOnly,
  onSaved,
}) {
  // row - исходная строка сервера (с заглушками), key для API собирается
  // из ее значений первичного ключа (или всех колонок без PK).
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(null);
  const [isNull, setIsNull] = useState(false);
  const [bytes, setBytes] = useState(null); // Uint8Array | null (null = NULL)
  const [view, setView] = useState('bin');
  const [textDraft, setTextDraft] = useState('');
  const [textDirty, setTextDirty] = useState(false);
  const [fileName, setFileName] = useState('');
  const [objectUrl, setObjectUrl] = useState(null);
  const [mimeType, setMimeType] = useState('');
  const fileInputRef = useRef(null);
  const closedRef = useRef(false);

  const cellKey = useMemo(
    () => (primaryKey.length > 0
      ? Object.fromEntries(primaryKey.map((name) => [name, row ? row[name] : null]))
      : Object.fromEntries(
          (columns || []).map((c) => [c.name, row ? row[c.name] : null])
        )),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [open, column]
  );

  const resetState = useCallback(() => {
    setError(null);
    setIsNull(false);
    setBytes(null);
    setView('bin');
    setTextDraft('');
    setTextDirty(false);
    setFileName('');
    setMimeType('');
  }, []);

  // Загрузка содержимого ячейки при открытии диалога.
  useEffect(() => {
    if (!open) return;
    closedRef.current = false;
    resetState();
    setLoading(true);
    readBlobCell(connectionId, { database, table, column, key: cellKey })
      .then((data) => {
        if (closedRef.current) return;
        if (data.is_null) {
          setIsNull(true);
          setBytes(null);
          setView('bin');
        } else {
          const arr = Uint8Array.from(atob(data.data_base64), (ch) => ch.charCodeAt(0));
          setIsNull(false);
          setBytes(arr);
          setView(detectView(arr));
          setTextDraft(arr.length <= TEXT_LIMIT ? bytesToText(arr) : '');
          setTextDirty(false);
        }
      })
      .catch((err) => setError(err.message || 'Не удалось прочитать BLOB-поле'))
      .finally(() => {
        if (!closedRef.current) setLoading(false);
      });
    return () => {
      closedRef.current = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  // object URL для превью рисунка/PDF пересоздается при смене байтов.
  useEffect(() => {
    if (objectUrl) {
      URL.revokeObjectURL(objectUrl);
      setObjectUrl(null);
    }
    if (!open || !bytes || bytes.length === 0) return undefined;
    let type = '';
    if (view === 'image') type = mimeType || 'image/png';
    if (view === 'pdf') type = mimeType || 'application/pdf';
    if (!type) return undefined;
    const url = URL.createObjectURL(new Blob([bytes], { type }));
    setObjectUrl(url);
    return () => URL.revokeObjectURL(url);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, bytes, view, mimeType]);

  const currentBytes = useMemo(() => {
    if (isNull) return null;
    if ((view === 'text' || view === 'python' || view === 'javascript') && textDirty) {
      return textToBytes(textDraft);
    }
    return bytes;
  }, [isNull, view, textDirty, textDraft, bytes]);

  const handleFile = useCallback((event) => {
    const file = event.target.files && event.target.files[0];
    event.target.value = ''; // чтобы повторный выбор того же файла тоже вызвал onChange
    if (!file) return;
    file.arrayBuffer().then((buffer) => {
      const arr = new Uint8Array(buffer);
      setIsNull(false);
      setBytes(arr);
      setFileName(file.name);
      setMimeType(file.type || '');
      setView(detectView(arr));
      setTextDraft(arr.length <= TEXT_LIMIT ? bytesToText(arr) : '');
      setTextDirty(false);
      setError(null);
    });
  }, []);

  const handleSave = useCallback(async () => {
    if (readOnly) return;
    setSaving(true);
    setError(null);
    try {
      // chunked() уже возвращает строку с кодами символов 0-255 - её
      // достаточно передать в btoa. (Ранее строку дополнительно оборачивали
      // в String.fromCharCode(...строка): спред раскладывал её на отдельные
      // символы-аргументы, ToUint16 каждого не-числового символа давал 0 -
      // сохраненное значение превращалось в нули, порча данных.)
      const dataBase64 = currentBytes ? btoa(chunked(currentBytes)) : '';
      await writeBlobCell(connectionId, {
        database,
        table,
        column,
        key: cellKey,
        isNull,
        dataBase64,
      });
      if (onSaved) onSaved();
      onClose();
    } catch (err) {
      setError(err.message || 'Не удалось записать BLOB-поле');
    } finally {
      setSaving(false);
    }
  }, [readOnly, currentBytes, connectionId, database, table, column, cellKey, isNull, onSaved, onClose]);

  const handleSetNull = useCallback(() => {
    setIsNull(true);
    setBytes(null);
    setTextDraft('');
    setTextDirty(false);
    setError(null);
  }, []);

  const handleDownload = useCallback(() => {
    if (!currentBytes || currentBytes.length === 0) return;
    const ext = fileNameIncludesExt() || 'bin';
    const url = URL.createObjectURL(new Blob([currentBytes]));
    const link = document.createElement('a');
    link.href = url;
    link.download = `${table}_${column}_${ext}`;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    URL.revokeObjectURL(url);
    function fileNameIncludesExt() {
      const dot = (fileName || '').lastIndexOf('.');
      if (dot > 0) return fileName.slice(dot + 1);
      if (view === 'pdf') return 'pdf';
      if (view === 'image') return 'png';
      if (view === 'python') return 'py';
      if (view === 'javascript') return 'js';
      if (view === 'text') return 'txt';
      return 'bin';
    }
  }, [currentBytes, fileName, view, table, column]);

  if (!open) return null;

  const sizeInfo = isNull
    ? 'NULL (пусто)'
    : currentBytes
      ? formatBytes(currentBytes.length) + (bytes && !textDirty ? '' : '')
      : '0 Б';

  return (
    <div
      className="modal d-block"
      tabIndex={-1}
      role="dialog"
      aria-modal="true"
      style={{ backgroundColor: 'rgba(0,0,0,0.5)' }}
    >
      <div className="modal-dialog modal-xl modal-dialog-scrollable">
        <div className="modal-content">
          <div className="modal-header py-2">
            <h5 className="modal-title h6">
              BLOB-поле: {table} → {column}
            </h5>
            <button type="button" className="btn-close" onClick={onClose} aria-label="Закрыть" />
          </div>
          <div className="modal-body">
            {error && <div className="alert alert-danger py-2">{error}</div>}
            {loading ? (
              <div className="text-muted py-4 text-center">Загрузка содержимого поля...</div>
            ) : (
              <>
                <div className="d-flex flex-wrap align-items-center gap-2 mb-3">
                  <span className="badge text-bg-secondary">
                    {isNull ? 'NULL' : sizeInfo}
                  </span>
                  {fileName && <span className="badge text-bg-light border">{fileName}</span>}
                  <select
                    className="form-select form-select-sm"
                    style={{ maxWidth: 300 }}
                    value={view}
                    onChange={(e) => setView(e.target.value)}
                    aria-label="Тип содержимого"
                  >
                    {VIEW_TYPES.map((type) => (
                      <option key={type.value} value={type.value}>
                        {type.label}
                      </option>
                    ))}
                  </select>
                  <button
                    type="button"
                    className="btn btn-sm btn-outline-secondary"
                    onClick={handleDownload}
                    disabled={isNull || !currentBytes || currentBytes.length === 0}
                  >
                    Скачать
                  </button>
                  {!readOnly && (
                    <>
                      <button
                        type="button"
                        className="btn btn-sm btn-outline-primary"
                        onClick={() => fileInputRef.current && fileInputRef.current.click()}
                      >
                        Загрузить файл…
                      </button>
                      <button
                        type="button"
                        className="btn btn-sm btn-outline-danger"
                        onClick={handleSetNull}
                        disabled={isNull}
                      >
                        Записать NULL
                      </button>
                    </>
                  )}
                  <input
                    ref={fileInputRef}
                    type="file"
                    className="d-none"
                    onChange={handleFile}
                  />
                </div>

                <div className="border rounded bg-body-tertiary p-2 blob-editor-content">
                  {isNull ? (
                    <div className="text-muted py-4 text-center">
                      Поле содержит NULL. Загрузите файл или введите текст, затем сохраните.
                    </div>
                  ) : view === 'bin' ? (
                    <pre className="mb-0 small text-nowrap">{toHexDump(currentBytes || new Uint8Array(0))}</pre>
                  ) : view === 'image' ? (
                    objectUrl ? (
                      <img
                        src={objectUrl}
                        alt="Содержимое BLOB-поля"
                        className="img-fluid blob-editor-image"
                      />
                    ) : (
                      <div className="text-muted py-4 text-center">
                        Не удалось показать рисунок (данные не похожи на изображение).
                      </div>
                    )
                  ) : view === 'pdf' ? (
                    objectUrl ? (
                      <iframe
                        src={objectUrl}
                        title="PDF-документ"
                        className="w-100 blob-editor-pdf"
                      />
                    ) : (
                      <div className="text-muted py-4 text-center">
                        Не удалось открыть PDF-просмотр.
                      </div>
                    )
                  ) : (
                    <textarea
                      className="form-control font-monospace small"
                      rows={16}
                      value={
                        currentBytes && currentBytes.length > TEXT_LIMIT
                          ? '(содержимое больше 2 МБ - текстовый редактор отключен, используйте BIN или скачивание)'
                          : textDraft
                      }
                      onChange={(e) => {
                        setTextDraft(e.target.value);
                        setTextDirty(true);
                      }}
                      readOnly={readOnly}
                      spellCheck={false}
                    />
                  )}
                </div>
              </>
            )}
          </div>
          <div className="modal-footer py-2">
            <button type="button" className="btn btn-sm btn-secondary" onClick={onClose}>
              Закрыть
            </button>
            {!readOnly && (
              <button
                type="button"
                className="btn btn-sm btn-primary"
                onClick={handleSave}
                disabled={saving || loading}
              >
                {saving ? 'Сохранение...' : 'Сохранить в поле'}
              </button>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

// base64 для больших массивов: btoa(String.fromCharCode(...arr)) валится
// на call stack size, кодируем порциями по 32 КБ.
function chunked(bytes) {
  const parts = [];
  const step = 32768;
  for (let i = 0; i < bytes.length; i += step) {
    parts.push(String.fromCharCode(...bytes.subarray(i, i + step)));
  }
  return parts.join('');
}
