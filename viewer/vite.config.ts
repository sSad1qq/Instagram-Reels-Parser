import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwind from '@tailwindcss/vite'

export default defineConfig({
  plugins: [react(), tailwind()],
  build: {
    license: { fileName: 'licenses.md' },
    assetsInlineLimit: 0,
    outDir: '../src/reels/runtime/dist',
    emptyOutDir: true,
  },
})
