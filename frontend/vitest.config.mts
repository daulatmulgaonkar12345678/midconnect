import { defineConfig } from 'vitest/config';
import react from '@vitejs/plugin-react';
import { fileURLToPath, URL } from 'node:url';

export default defineConfig({
  // Vitest bundles its own nested Vite; the react plugin's type comes from the
  // root Vite. The runtime is compatible, so the type mismatch is cast here only.
  plugins: [react() as any],
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
  test: {
    environment: 'jsdom',
    globals: false,
    include: ['tests/components/**/*.test.{ts,tsx}'],
    setupFiles: ['tests/components/setup.ts'],
    restoreMocks: true,
    clearMocks: true,
  },
});
