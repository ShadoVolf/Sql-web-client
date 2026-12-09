import { useEffect, useRef } from 'react';
import { basicSetup } from 'codemirror';
import { EditorState } from '@codemirror/state';
import { EditorView, keymap } from '@codemirror/view';
import { MSSQL, MySQL, SQLite, StandardSQL, sql } from '@codemirror/lang-sql';

export const SQL_TEMPLATES = [
  {
    id: 'select',
    label: 'SELECT выборка',
    build: (table) => `SELECT *\nFROM ${table || 'table_name'}\nORDER BY 1;`,
  },
  {
    id: 'where',
    label: 'SELECT с фильтром',
    build: (table) => `SELECT *\nFROM ${table || 'table_name'}\nWHERE id = 1;`,
  },
  {
    id: 'group',
    label: 'COUNT + GROUP BY',
    build: (table) => `SELECT col, COUNT(*) AS cnt\nFROM ${table || 'table_name'}\nGROUP BY col\nORDER BY cnt DESC;`,
  },
  {
    id: 'insert',
    label: 'INSERT вставка',
    build: (table) => `INSERT INTO ${table || 'table_name'} (col1, col2)\nVALUES ('val1', 'val2');`,
  },
  {
    id: 'update',
    label: 'UPDATE с WHERE',
    build: (table) => `UPDATE ${table || 'table_name'}\nSET col1 = 'new_value'\nWHERE id = 1;`,
  },
  {
    id: 'delete',
    label: 'DELETE с WHERE',
    build: (table) => `DELETE FROM ${table || 'table_name'}\nWHERE id = 1;`,
  },
];

function resolveDialect(kind) {
  if (kind === 'mysql') return MySQL;
  if (kind === 'mssql') return MSSQL;
  if (kind === 'sqlite') return SQLite;
  return StandardSQL;
}

// Редактор SQL на CodeMirror 6 (P3.6): подсветка синтаксиса, подсказки таблиц и колонок, Ctrl+Enter.
export default function SqlEditor({ value, onChange, onRun, kind, schema }) {
  const hostRef = useRef(null);
  const viewRef = useRef(null);
  const onChangeRef = useRef(onChange);
  const onRunRef = useRef(onRun);

  onChangeRef.current = onChange;
  onRunRef.current = onRun;

  useEffect(() => {
    if (!hostRef.current) return undefined;

    const runKeymap = keymap.of([
      {
        key: 'Mod-Enter',
        run: () => {
          if (onRunRef.current) onRunRef.current();
          return true;
        },
      },
    ]);

    const state = EditorState.create({
      doc: value || '',
      extensions: [
        basicSetup,
        runKeymap,
        sql({
          dialect: resolveDialect(kind),
          schema: schema || {},
          upperCaseKeywords: true,
        }),
        EditorView.updateListener.of((update) => {
          if (update.docChanged && onChangeRef.current) {
            onChangeRef.current(update.state.doc.toString());
          }
        }),
        EditorView.theme({
          '&': {
            height: '220px',
            // Переменные Bootstrap Color Modes (этап 11): фон и рамка
            // редактора следуют за светлой/темной темой интерфейса
            border: '1px solid var(--bs-border-color)',
            borderRadius: '0.375rem',
            fontSize: '14px',
            backgroundColor: 'var(--bs-body-bg)',
          },
          '.cm-scroller': {
            overflow: 'auto',
            fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace',
          },
        }),
      ],
    });

    const view = new EditorView({
      state,
      parent: hostRef.current,
    });
    viewRef.current = view;

    return () => {
      view.destroy();
      viewRef.current = null;
    };
  }, [kind, schema]);

  useEffect(() => {
    const view = viewRef.current;
    if (!view) return;
    const current = view.state.doc.toString();
    if (value !== current) {
      view.dispatch({
        changes: { from: 0, to: current.length, insert: value || '' },
      });
    }
  }, [value]);

  return <div ref={hostRef} />;
}
