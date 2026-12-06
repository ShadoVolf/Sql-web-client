import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// В разработке /api и /ws проксируются на FastAPI, в сборке их проксирует nginx.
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
