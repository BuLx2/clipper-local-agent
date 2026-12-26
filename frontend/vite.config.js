import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { resolve } from "path";

// Two-page app: index.html (the Clipper console) and village.html (the
// standalone Agent Village), sharing no layout or navigation. Vite's
// dev server serves any .html file at the project root automatically
// with no config needed -- this rollupOptions.input block is only
// needed so `npm run build` also produces village.html's bundle
// (without it, `npm run dev` would work fine but a production build
// would silently only include index.html).
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
  },
  build: {
    rollupOptions: {
      input: {
        main: resolve(__dirname, "index.html"),
        village: resolve(__dirname, "village.html"),
      },
    },
  },
});