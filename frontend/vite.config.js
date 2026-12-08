import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// В разработке /api и /ws проксируются на FastAPI; в рантайме собранная статика
// раздается самим Python-сервером (FastAPI, StaticFiles), nginx не используется (P5.11).
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      '/api': { target: 'http://localhost:8000', changeOrigin: true },
      '/ws': { target: 'ws://localhost:8000', ws: true },
    },
  },
});
