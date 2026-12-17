import com.healthmarketscience.jackcess.ColumnBuilder;
import com.healthmarketscience.jackcess.DataType;
import com.healthmarketscience.jackcess.Database;
import com.healthmarketscience.jackcess.DatabaseBuilder;
import com.healthmarketscience.jackcess.Table;
import com.healthmarketscience.jackcess.TableBuilder;

import java.io.File;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.text.SimpleDateFormat;
import java.util.ArrayList;
import java.util.Base64;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

/**
 * Создание файла Microsoft Access (.mdb) с таблицами и данными (Этап 25).
 *
 * Вызывается из Python-сервиса mdb_export: получает путь к спецификации
 * JSON (UTF-8), собирает базу через Jackcess (V1997/V2000/V2003 - Jet 3/4)
 * и печатает результат JSON в stdout:
 *
 *   {"ok": true, "rows": 123, "tables": 6, "written": ["Crystal Data", ...]}
 *   {"ok": false, "error": "текст ошибки"}
 *
 * Спецификация:
 * {
 *   "output": "/путь/файл.mdb",
 *   "version": "V2000",            // V1997 | V2000 | V2003 | V2007
 *   "tables": [
 *     {
 *       "name": "Crystal Data",
 *       "columns": [
 *         {"name": "strCrystalID", "type": "TEXT", "length": 50},
 *         {"name": "nCount",       "type": "LONG"},
 *         {"name": "nBig",         "type": "BIGINT"},
 *         {"name": "nShort",        "type": "SHORT"},
 *         {"name": "fFreq",        "type": "DOUBLE"},
 *         {"name": "bFlag",        "type": "BOOLEAN"},
 *         {"name": "dWhen",        "type": "DATE"},
 *         {"name": "txt",          "type": "MEMO"},
 *         {"name": "bin",          "type": "OLE"}
 *       ],
 *       "rows": [["XL001", 3, 10.5, true, "2026-01-10 12:00:00", "...", "<base64>"], ...]
 *     }
 *   ]
 * }
 *
 * Типы значений в rows: null, строка, число (long/double), true/false.
 * DATE - строка ISO "yyyy-MM-dd[ HH:mm:ss]" либо "dd.MM.yyyy[ HH:mm:ss]";
 * OLE - строка base64.
 *
 * Сборка (требуется JDK, классы коммитятся в lib рядом с jar):
 *   javac --release 8 -cp "lib/*" -d . MdbWriter.java
 */
public class MdbWriter {

    private static final int BATCH = 500;

    public static void main(String[] args) {
        try {
            if (args.length < 1) {
                throw new IllegalArgumentException("использование: MdbWriter <spec.json>");
            }
            byte[] raw = Files.readAllBytes(Paths.get(args[0]));
            Object parsed = new Json(new String(raw, StandardCharsets.UTF_8)).parse();
            if (!(parsed instanceof Map)) {
                throw new IllegalArgumentException("спецификация должна быть JSON-объектом");
            }
            Map<String, Object> result = build((Map<String, Object>) parsed);
            System.out.println(resultJson(result));
        } catch (Throwable t) {
            String message = t.getMessage();
            if (message == null || message.isEmpty()) {
                message = String.valueOf(t);
            }
            System.out.println("{\"ok\": false, \"error\": " + Json.quote(message) + "}");
            System.exit(1);
        }
    }

    private static Map<String, Object> build(Map<String, Object> spec) throws Exception {
        String output = str(spec.get("output"));
        if (output.isEmpty()) {
            throw new IllegalArgumentException("не задан путь результата (output)");
        }
        Database.FileFormat format = fileFormat(str(spec.get("version")));
        List<Object> tables = list(spec.get("tables"));
        if (tables.isEmpty()) {
            throw new IllegalArgumentException("не заданы таблицы (tables)");
        }
        File outFile = new File(output);
        File parent = outFile.getAbsoluteFile().getParentFile();
        if (parent != null && !parent.exists() && !parent.mkdirs()) {
            throw new IllegalStateException("не удалось создать каталог " + parent);
        }

        Database db = new DatabaseBuilder(outFile).setFileFormat(format).create();
        long totalRows = 0;
        List<Object> written = new ArrayList<>();
        try {
            for (Object tableSpecObj : tables) {
                Map<String, Object> tableSpec = (Map<String, Object>) tableSpecObj;
                String name = str(tableSpec.get("name"));
                List<Object> columnSpecs = list(tableSpec.get("columns"));
                if (name.isEmpty() || columnSpecs.isEmpty()) {
                    throw new IllegalArgumentException("таблица без имени или колонок");
                }
                String[] colNames = new String[columnSpecs.size()];
                String[] colTypes = new String[columnSpecs.size()];
                TableBuilder tb = new TableBuilder(name);
                for (int i = 0; i < columnSpecs.size(); i++) {
                    Map<String, Object> colSpec = (Map<String, Object>) columnSpecs.get(i);
                    colNames[i] = str(colSpec.get("name"));
                    colTypes[i] = str(colSpec.get("type")).toUpperCase(Locale.ROOT);
                    int length = intValue(colSpec.get("length"), 0);
                    tb.addColumn(columnBuilder(colNames[i], colTypes[i], length));
                }
                Table table = tb.toTable(db);
                List<Object[]> batch = new ArrayList<>();
                for (Object rowObj : list(tableSpec.get("rows"))) {
                    List<Object> row = (List<Object>) rowObj;
                    if (row.size() != colNames.length) {
                        throw new IllegalArgumentException(
                                "таблица \"" + name + "\": строка с " + row.size()
                                        + " значениями вместо " + colNames.length);
                    }
                    Object[] values = new Object[colNames.length];
                    for (int i = 0; i < colNames.length; i++) {
                        values[i] = convert(row.get(i), colTypes[i]);
                    }
                    batch.add(values);
                    if (batch.size() >= BATCH) {
                        table.addRows(batch);
                        batch.clear();
                    }
                }
                if (!batch.isEmpty()) {
                    table.addRows(batch);
                }
                table.reset();  // сброс внутреннего кеша страниц между таблицами
                written.add(name);
                totalRows += list(tableSpec.get("rows")).size();
            }
        } finally {
            try {
                db.flush();
            } finally {
                db.close();
            }
        }
        Map<String, Object> result = new HashMap<>();
        result.put("ok", Boolean.TRUE);
        result.put("rows", totalRows);
        result.put("tables", written.size());
        result.put("written", written);
        return result;
    }

    private static Database.FileFormat fileFormat(String name) {
        if (name.isEmpty() || "V2000".equalsIgnoreCase(name)) {
            return Database.FileFormat.V2000;
        }
        for (Database.FileFormat fmt : Database.FileFormat.values()) {
            if (fmt.name().equalsIgnoreCase(name)) {
                return fmt;
            }
        }
        throw new IllegalArgumentException("неизвестная версия файла Access: " + name);
    }

    private static ColumnBuilder columnBuilder(String name, String type, int length) {
        if ("TEXT".equals(type)) {
            int units = length > 0 ? Math.min(length, 255) : 50;
            return new ColumnBuilder(name, DataType.TEXT).setLengthInUnits(units);
        }
        DataType dataType;
        if ("MEMO".equals(type)) {
            dataType = DataType.MEMO;
        } else if ("LONG".equals(type)) {
            dataType = DataType.LONG;
        } else if ("BIGINT".equals(type)) {
            dataType = DataType.BIG_INT;
        } else if ("SHORT".equals(type)) {
            dataType = DataType.INT;  // 2-байтовый Integer (в Jackcess 4 - INT)
        } else if ("DOUBLE".equals(type)) {
            dataType = DataType.DOUBLE;
        } else if ("BOOLEAN".equals(type)) {
            dataType = DataType.BOOLEAN;
        } else if ("DATE".equals(type)) {
            dataType = DataType.SHORT_DATE_TIME;
        } else if ("OLE".equals(type)) {
            dataType = DataType.OLE;
        } else {
            throw new IllegalArgumentException("неизвестный тип колонки: " + type);
        }
        return new ColumnBuilder(name, dataType);
    }

    private static Object convert(Object value, String type) {
        if (value == null) {
            return null;
        }
        switch (type) {
            case "TEXT":
            case "MEMO":
                return value instanceof String ? value : String.valueOf(value);
            case "LONG": {
                long num = number(value).longValue();
                if (num < Integer.MIN_VALUE || num > Integer.MAX_VALUE) {
                    throw new IllegalArgumentException(
                            "значение " + num + " не помещается в колонку LONG (Jet 4 байт)");
                }
                return (int) num;
            }
            case "BIGINT":
                return number(value).longValue();
            case "SHORT": {
                long num = number(value).longValue();
                if (num < Short.MIN_VALUE || num > Short.MAX_VALUE) {
                    throw new IllegalArgumentException(
                            "значение " + num + " не помещается в колонку SHORT (2 байта)");
                }
                return (short) num;
            }
            case "DOUBLE":
                return number(value).doubleValue();
            case "BOOLEAN":
                if (value instanceof Boolean) {
                    return value;
                }
                return number(value).doubleValue() != 0.0;
            case "DATE":
                return parseDate(value);
            case "OLE":
                if (value instanceof String) {
                    return Base64.getDecoder().decode((String) value);
                }
                throw new IllegalArgumentException("OLE-значение должно быть base64-строкой");
            default:
                throw new IllegalArgumentException("неизвестный тип колонки: " + type);
        }
    }

    private static java.util.Date parseDate(Object value) {
        if (value instanceof java.util.Date) {
            return (java.util.Date) value;
        }
        String text = String.valueOf(value).trim();
        if (text.isEmpty()) {
            return null;
        }
        String[] patterns = {
                "yyyy-MM-dd'T'HH:mm:ss", "yyyy-MM-dd HH:mm:ss", "yyyy-MM-dd",
                "dd.MM.yyyy HH:mm:ss", "dd.MM.yyyy", "dd.MM.yy"
        };
        for (String pattern : patterns) {
            try {
                SimpleDateFormat fmt = new SimpleDateFormat(pattern, Locale.ROOT);
                fmt.setLenient(false);
                return fmt.parse(text);
            } catch (java.text.ParseException ignored) {
                // пробуем следующий формат
            }
        }
        throw new IllegalArgumentException("не удалось разобрать дату: \"" + text + "\"");
    }

    private static Number number(Object value) {
        if (value instanceof Number) {
            return (Number) value;
        }
        if (value instanceof Boolean) {
            return ((Boolean) value) ? 1 : 0;
        }
        String text = String.valueOf(value).trim().replace(',', '.');
        try {
            if (text.indexOf('.') < 0 && text.indexOf('E') < 0 && text.indexOf('e') < 0) {
                return Long.parseLong(text);
            }
            return Double.parseDouble(text);
        } catch (NumberFormatException e) {
            throw new IllegalArgumentException("ожидалось число, получено \"" + value + "\"");
        }
    }

    private static String str(Object value) {
        return value == null ? "" : String.valueOf(value);
    }

    private static int intValue(Object value, int fallback) {
        if (value instanceof Number) {
            return ((Number) value).intValue();
        }
        if (value instanceof String) {
            try {
                return Integer.parseInt((String) value);
            } catch (NumberFormatException ignored) {
                return fallback;
            }
        }
        return fallback;
    }

    @SuppressWarnings("unchecked")
    private static List<Object> list(Object value) {
        if (value instanceof List) {
            return (List<Object>) value;
        }
        return new ArrayList<>();
    }

    private static String resultJson(Map<String, Object> result) {
        StringBuilder sb = new StringBuilder(128);
        sb.append("{\"ok\": true, \"rows\": ").append(result.get("rows"));
        sb.append(", \"tables\": ").append(result.get("tables"));
        sb.append(", \"written\": [");
        List<Object> written = (List<Object>) result.get("written");
        for (int i = 0; i < written.size(); i++) {
            if (i > 0) {
                sb.append(", ");
            }
            sb.append(Json.quote(String.valueOf(written.get(i))));
        }
        sb.append("]}");
        return sb.toString();
    }
}

/** Минимальный JSON-парсер для спецификации из Python (объекты, массивы, строки,
 *  числа long/double, true/false/null). */
final class Json {

    private final String s;
    private int i;

    Json(String s) {
        this.s = s == null ? "" : s;
    }

    Object parse() {
        skip();
        Object value = value();
        skip();
        if (i < s.length()) {
            throw new IllegalArgumentException("лишние символы JSON на позиции " + i);
        }
        return value;
    }

    static String quote(String text) {
        StringBuilder sb = new StringBuilder(text.length() + 8);
        sb.append('"');
        for (int k = 0; k < text.length(); k++) {
            char c = text.charAt(k);
            switch (c) {
                case '"':  sb.append("\\\""); break;
                case '\\': sb.append("\\\\"); break;
                case '\n': sb.append("\\n"); break;
                case '\r': sb.append("\\r"); break;
                case '\t': sb.append("\\t"); break;
                case '\b': sb.append("\\b"); break;
                case '\f': sb.append("\\f"); break;
                default:
                    if (c < 0x20) {
                        sb.append(String.format("\\u%04x", (int) c));
                    } else {
                        sb.append(c);
                    }
            }
        }
        sb.append('"');
        return sb.toString();
    }

    private Object value() {
        char c = peek();
        switch (c) {
            case '{': return object();
            case '[': return array();
            case '"': return string();
            case 't': expect("true");  return Boolean.TRUE;
            case 'f': expect("false"); return Boolean.FALSE;
            case 'n': expect("null");  return null;
            default:  return number();
        }
    }

    private Map<String, Object> object() {
        Map<String, Object> map = new HashMap<>();
        i++;  // '{'
        skip();
        if (peek() == '}') {
            i++;
            return map;
        }
        while (true) {
            skip();
            if (peek() != '"') {
                throw new IllegalArgumentException("ключ объекта должен быть строкой (позиция " + i + ")");
            }
            String key = string();
            skip();
            if (peek() != ':') {
                throw new IllegalArgumentException("ожидалось ':' в объекте (позиция " + i + ")");
            }
            i++;
            skip();
            map.put(key, value());
            skip();
            char c = peek();
            if (c == ',') {
                i++;
            } else if (c == '}') {
                i++;
                return map;
            } else {
                throw new IllegalArgumentException("ожидалось ',' или '}' (позиция " + i + ")");
            }
        }
    }

    private List<Object> array() {
        List<Object> list = new ArrayList<>();
        i++;  // '['
        skip();
        if (peek() == ']') {
            i++;
            return list;
        }
        while (true) {
            skip();
            list.add(value());
            skip();
            char c = peek();
            if (c == ',') {
                i++;
            } else if (c == ']') {
                i++;
                return list;
            } else {
                throw new IllegalArgumentException("ожидалось ',' или ']' (позиция " + i + ")");
            }
        }
    }

    private String string() {
        StringBuilder sb = new StringBuilder();
        i++;  // '"'
        while (true) {
            if (i >= s.length()) {
                throw new IllegalArgumentException("незакрытая строка JSON");
            }
            char c = s.charAt(i++);
            if (c == '"') {
                return sb.toString();
            }
            if (c == '\\') {
                if (i >= s.length()) {
                    throw new IllegalArgumentException("незакрытая escape-последовательность");
                }
                char esc = s.charAt(i++);
                switch (esc) {
                    case '"':  sb.append('"');  break;
                    case '\\': sb.append('\\'); break;
                    case '/':  sb.append('/');  break;
                    case 'b':  sb.append('\b'); break;
                    case 'f':  sb.append('\f'); break;
                    case 'n':  sb.append('\n'); break;
                    case 'r':  sb.append('\r'); break;
                    case 't':  sb.append('\t'); break;
                    case 'u':
                        if (i + 4 > s.length()) {
                            throw new IllegalArgumentException("короткая \\uXXXX последовательность");
                        }
                        sb.append((char) Integer.parseInt(s.substring(i, i + 4), 16));
                        i += 4;
                        break;
                    default:
                        throw new IllegalArgumentException("неизвестный escape: \\" + esc);
                }
            } else {
                sb.append(c);
            }
        }
    }

    private Number number() {
        int start = i;
        if (peek() == '-') {
            i++;
        }
        boolean fp = false;
        while (i < s.length()) {
            char c = s.charAt(i);
            if (c >= '0' && c <= '9') {
                i++;
            } else if (c == '.' || c == 'e' || c == 'E' || c == '+' || c == '-') {
                fp = fp || c == '.' || c == 'e' || c == 'E';
                i++;
            } else {
                break;
            }
        }
        String text = s.substring(start, i);
        if (text.isEmpty() || text.equals("-")) {
            throw new IllegalArgumentException("ожидалось значение JSON (позиция " + start + ")");
        }
        try {
            if (!fp) {
                try {
                    return Long.parseLong(text);
                } catch (NumberFormatException big) {
                    return Double.parseDouble(text);
                }
            }
            return Double.parseDouble(text);
        } catch (NumberFormatException e) {
            throw new IllegalArgumentException("неверное число JSON: \"" + text + "\"");
        }
    }

    private void expect(String word) {
        if (!s.startsWith(word, i)) {
            throw new IllegalArgumentException("ожидалось " + word + " (позиция " + i + ")");
        }
        i += word.length();
    }

    private char peek() {
        if (i >= s.length()) {
            throw new IllegalArgumentException("неожиданный конец JSON");
        }
        return s.charAt(i);
    }

    private void skip() {
        while (i < s.length()) {
            char c = s.charAt(i);
            if (c == ' ' || c == '\t' || c == '\n' || c == '\r') {
                i++;
            } else {
                break;
            }
        }
    }
}
