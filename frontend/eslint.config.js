// ESLint (flat config): минимальная защита от класса ошибок, который
// прошел в релиз v1.0.4 - buildColumnDefs использовала переменную editable,
// удаленную из сигнатуры (ReferenceError при первом рендере таблицы,
// пустое окно вместо грида). Vite-сборка такой код пропускает (синтаксис
// валиден), no-undef поймал бы его до коммита. Запуск: npm run lint
// (и шаг в CI). no-unused-vars и exhaustive-deps - предупреждения:
// легаси-код содержит шум этого рода, а в CI ошибкой считаются только
// ошибки (no-undef, rules-of-hooks и т.п.).
import js from '@eslint/js';
import reactHooks from 'eslint-plugin-react-hooks';
import globals from 'globals';

export default [
  {
    ignores: ['dist/**', 'node_modules/**'],
  },
  js.configs.recommended,
  {
    files: ['**/*.{js,jsx}'],
    plugins: {
      'react-hooks': reactHooks,
    },
    languageOptions: {
      ecmaVersion: 2023,
      sourceType: 'module',
      parserOptions: { ecmaFeatures: { jsx: true } },
      globals: { ...globals.browser },
    },
    rules: {
      'no-unused-vars': 'warn',
      'react-hooks/rules-of-hooks': 'error',
      'react-hooks/exhaustive-deps': 'warn',
    },
  },
];
