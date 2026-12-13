import { api } from './client.js';

// REST-клиент конвертера файлов (Этап 28): открыть один файл и
// преобразовать его в другой формат. Вход - .dbf/.mdt/.mdb/.accdb/.qcc/
// .run/.db/.sqlite/.csv/.xlsx/.json, выход - csv/xlsx/json/sqlite/dbf/
// mdt/mdb (services/file_convert.py бэкенда).

// Каталог форматов конвертера: вход, выход, кодировки DBF/MDT,
// готовность MDB-писателя (JRE + tools/mdb-writer)
export async function fetchConvertFormats() {
  const response = await api.get('/file-convert/formats');
  return response.data;
}

// Конвертация загруженного файла в целевой формат (multipart).
// Ответ - blob файла-приемника с Content-Disposition (имя источника
// с расширением выбранного формата).
export async function convertFile(file, { targetFormat, encoding }) {
  const form = new FormData();
  form.append('file', file);
  form.append('target_format', targetFormat);
  form.append('encoding', encoding || 'cp866');
  const response = await api.post('/file-convert', form, {
    responseType: 'blob',
    timeout: 300000,
  });
  return response;
}

// Человекочитаемое имя входного формата по расширению файла
export function inputFormatLabel(formats, filename) {
  if (!filename) return null;
  const ext = filename.toLowerCase().match(/\.[^.]+$/)?.[0] || '';
  const item = formats?.input_formats?.find((f) => f.extension === ext);
  return item ? item.label : null;
}
