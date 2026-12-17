import { useCallback, useEffect, useRef, useState } from 'react';
import { convertFile, fetchConvertFormats } from '../api/fileConvert.js';

// Страница «Конвертер файлов» (Этап 28): открыть один файл и преобразовать
// его в другой формат. Опыт Temperature_Measure (DashBoard_New): при
// обработке данные файла любой установки приводятся к единому представлению
// и сохраняются в нужном формате - здесь то же преобразование выполняет
// сервер (backend/app/services/file_convert.py). Вход - файлы установок
// (KH7700 .dbf, TTS-100/CNA-300 .mdt, W2200/Saunders .mdb, ТЧХ2200 .db)
// и обычные форматы (CSV/XLSX/JSON); выход - csv/xlsx/json/sqlite(.db)/
// dbf/mdt/mdb. Отдельный сценарий - сохранение файла из БД в желаемом
// формате - на странице «Файлы измерений».

function downloadBlob(response, fallbackName) {
  const type = response.headers?.['content-type'] || 'application/octet-stream';
  const disposition = response.headers?.['content-disposition'] || '';
  const star = /filename\*=UTF-8''([^;]+)/i.exec(disposition);
  let name = null;
  if (star) {
    try {
      name = decodeURIComponent(star[1]);
    } catch {
      name = null;
    }
  }
  if (!name) {
    const match = /filename="?([^";]+)"?/.exec(disposition);
    name = match ? match[1] : null;
  }
  const blob = new Blob([response.data], { type });
  const url = window.URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = name || fallbackName;
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  window.URL.revokeObjectURL(url);
}

function errorMessage(err, fallback) {
  return err?.response?.data?.error?.message || err?.message || fallback;
}

// Ошибка из blob-ответа: сервер при ошибке отвечает JSON, axios вернет Blob
async function blobErrorMessage(err, fallback) {
  if (err?.response?.data instanceof Blob) {
    try {
      const parsed = JSON.parse(await err.response.data.text());
      return parsed?.error?.message || fallback;
    } catch {
      return fallback;
    }
  }
  return errorMessage(err, fallback);
}

function sizeText(bytes) {
  if (bytes < 1024) return `${bytes} Б`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} КБ`;
  return `${(bytes / 1024 / 1024).toFixed(1)} МБ`;
}

export default function FileConverter() {
  const [formats, setFormats] = useState(null);
  const [formatsError, setFormatsError] = useState('');
  const [file, setFile] = useState(null);
  const [targetFormat, setTargetFormat] = useState('xlsx');
  const [encoding, setEncoding] = useState('cp866');
  const [converting, setConverting] = useState(false);
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');
  const inputRef = useRef(null);

  useEffect(() => {
    fetchConvertFormats()
      .then((data) => {
        setFormats(data);
        // MDB-писатель недоступен (нет JRE) - по умолчанию XLSX
        if (!data.output_formats?.some((f) => f.key === 'xlsx')) {
          setTargetFormat(data.output_formats?.[0]?.key || 'csv');
        }
      })
      .catch((err) => setFormatsError(errorMessage(err, 'Не удалось загрузить каталог форматов')));
  }, []);

  // DBF/MDT источник - показать выбор кодировки чтения
  const isDbfSource = /\.(dbf|mdt)$/i.test(file?.name || '');
  const targetList = formats?.output_formats || [];
  const selectedSpec = targetList.find((f) => f.key === targetFormat);

  const pickFile = useCallback((picked) => {
    setFile(picked || null);
    setNotice('');
    setError('');
  }, []);

  async function handleConvert() {
    if (!file || !targetFormat) return;
    setConverting(true);
    setError('');
    setNotice('');
    try {
      const response = await convertFile(file, { targetFormat, encoding });
      downloadBlob(response, `converted.${selectedSpec?.extension || 'bin'}`);
      setNotice(
        `Файл «${file.name}» преобразован в формат ${selectedSpec?.label || targetFormat}. ` +
          'Имя результата - имя источника с новым расширением.'
      );
    } catch (err) {
      setError(await blobErrorMessage(err, 'Не удалось преобразовать файл'));
    } finally {
      setConverting(false);
    }
  }

  return (
    <div className="container-fluid p-3">
      <h1 className="h4 mb-3">Конвертер файлов</h1>
      <p className="text-muted small">
        Откройте один файл и преобразуйте его в другой формат: файлы установок
        (KH7700 - .dbf, TTS-100/CNA-300 - .mdt, W2200/Saunders - .mdb/.accdb,
        ТЧХ2200 - .db SQLite) и обычные форматы (CSV, XLSX, JSON) читаются
        сервером в единое представление таблиц и собираются в выбранном формате.
        Сохранение файла из базы данных - на странице «Файлы измерений».
      </p>

      {formatsError && <div className="alert alert-danger py-2">{formatsError}</div>}

      <div className="card mb-3">
        <div className="card-header fw-semibold">1. Исходный файл</div>
        <div className="card-body">
          <input
            ref={inputRef}
            type="file"
            className="d-none"
            accept=".dbf,.mdt,.mdb,.accdb,.qcc,.run,.db,.sqlite,.csv,.xlsx,.json"
            onChange={(event) => pickFile(event.target.files?.[0] || null)}
          />
          <div
            role="button"
            tabIndex={0}
            className="border rounded p-4 text-center bg-body-tertiary"
            style={{ borderStyle: 'dashed' }}
            onClick={() => inputRef.current?.click()}
            onKeyDown={(event) => {
              if (event.key === 'Enter' || event.key === ' ') inputRef.current?.click();
            }}
            onDragOver={(event) => event.preventDefault()}
            onDrop={(event) => {
              event.preventDefault();
              pickFile(event.dataTransfer.files?.[0] || null);
            }}
          >
            {file ? (
              <>
                <div className="fw-semibold">{file.name}</div>
                <div className="text-muted small">{sizeText(file.size)}</div>
                {formats && (
                  <div className="text-muted small mt-1">
                    {formats.input_formats.find((f) => file.name.toLowerCase().endsWith(f.extension))
                      ? `Формат: ${
                          formats.input_formats.find((f) =>
                            file.name.toLowerCase().endsWith(f.extension)
                          ).label
                        }`
                      : 'Формат не поддерживается (см. список ниже)'}
                  </div>
                )}
              </>
            ) : (
              <>
                <div>Перетащите файл сюда или нажмите, чтобы выбрать</div>
                <div className="text-muted small mt-1">
                  .dbf, .mdt, .mdb, .accdb, .qcc, .run, .db (SQLite), .sqlite, .csv, .xlsx, .json
                </div>
              </>
            )}
          </div>
          {file && isDbfSource && (
            <div className="row g-2 align-items-end mt-2">
              <div className="col-md-3">
                <label className="form-label form-label-sm mb-1">
                  Кодировка DBF/MDT
                </label>
                <select
                  className="form-select form-select-sm"
                  value={encoding}
                  onChange={(event) => setEncoding(event.target.value)}
                >
                  <option value="cp866">cp866 (DOS)</option>
                  <option value="cp1251">cp1251 (Windows)</option>
                </select>
              </div>
            </div>
          )}
        </div>
      </div>

      <div className="card mb-3">
        <div className="card-header fw-semibold">2. Целевой формат</div>
        <div className="card-body">
          <div className="row g-2 align-items-end">
            <div className="col-md-4">
              <label className="form-label form-label-sm mb-1">Формат результата</label>
              <select
                className="form-select form-select-sm"
                value={targetFormat}
                onChange={(event) => setTargetFormat(event.target.value)}
                disabled={!targetList.length}
              >
                {targetList.map((f) => (
                  <option key={f.key} value={f.key}>
                    {f.label} ({f.extension})
                  </option>
                ))}
              </select>
            </div>
            <div className="col-md-4">
              <button
                type="button"
                className="btn btn-sm btn-success"
                onClick={handleConvert}
                disabled={!file || converting || !targetFormat}
                title="Сервер читает файл, переводит таблицы в единое представление и собирает файл выбранного формата"
              >
                {converting ? 'Преобразование...' : 'Преобразовать и скачать'}
              </button>
            </div>
          </div>
          {formats?.mdb_writer_available === false && (
            <div className="alert alert-warning py-2 mt-2 mb-0 small">
              Запись .mdb недоступна на сервере: не хватает {formats.mdb_writer_missing.join(', ')}.{' '}
              Формат .mdb будет недоступен, пока не установлен JRE
              (apt install default-jre-headless).
            </div>
          )}
          <div className="text-muted small mt-2">
            {formats?.notes?.map((note, index) => (
              <div key={index}>• {note}</div>
            ))}
          </div>
        </div>
      </div>

      {error && <div className="alert alert-danger py-2">{error}</div>}
      {notice && !error && <div className="alert alert-success py-2">{notice}</div>}

      {formats && (
        <div className="card">
          <div className="card-header fw-semibold">Поддерживаемые форматы</div>
          <div className="card-body">
            <div className="row">
              <div className="col-md-6">
                <h2 className="h6">Входные (исходные файлы)</h2>
                <ul className="small mb-0">
                  {formats.input_formats.map((f) => (
                    <li key={f.extension}>
                      <code>{f.extension}</code> - {f.label}
                    </li>
                  ))}
                </ul>
              </div>
              <div className="col-md-6">
                <h2 className="h6">Выходные (результат)</h2>
                <ul className="small mb-0">
                  {formats.output_formats.map((f) => (
                    <li key={f.key}>
                      <code>{f.extension}</code> - {f.label}
                    </li>
                  ))}
                </ul>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
