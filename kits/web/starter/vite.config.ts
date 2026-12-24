import { defineConfig } from 'vitest/config';

// Relative addresses, so the built files run from any folder. For more pages, add each .html file to rollupOptions.input.
export default defineConfig({
  base: './',
  test: { include: ['tests/**/*.test.ts'] },
});
