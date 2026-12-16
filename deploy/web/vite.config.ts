import { defineConfig, type Plugin } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

/** Keep only woff2 font sources from KaTeX CSS so offline dist excludes redundant woff/ttf assets. */
function katexWoff2OnlyPlugin(): Plugin {
  return {
    name: "katex-woff2-only",
    enforce: "pre",
    transform(code, id) {
      if (!id.includes("katex") || !id.endsWith(".css")) return null;
      const stripped = code.replace(
        /,\s*url\((?:"|')?fonts\/[^)"']+\.(?:woff|ttf)(?:"|')?\)\s*format\((?:"|')(?:woff|truetype)(?:"|')\)/g,
        "",
      );
      return stripped === code ? null : { code: stripped, map: null };
    },
  };
}

export default defineConfig({
  plugins: [katexWoff2OnlyPlugin(), react(), tailwindcss()],
  base: "./",
  build: {
    outDir: "../../src/wiki_context/ui_dist",
    emptyOutDir: true,
    sourcemap: false,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (
            id.includes("node_modules/react/") ||
            id.includes("node_modules/react-dom/") ||
            id.includes("node_modules/scheduler/")
          ) {
            return "vendor-react";
          }
          if (id.includes("node_modules/lucide-react/")) {
            return "vendor-icons";
          }
          if (id.includes("node_modules/@tauri-apps/")) {
            return "vendor-tauri";
          }
          if (
            id.includes("node_modules/mermaid/") ||
            id.includes("node_modules/@mermaid-js/")
          ) {
            return "vendor-mermaid";
          }
          if (
            id.includes("node_modules/echarts/") ||
            id.includes("node_modules/zrender/")
          ) {
            return "vendor-echarts";
          }
          if (id.includes("node_modules/katex/")) {
            return "vendor-katex";
          }
          if (id.includes("node_modules/@tanstack/")) {
            return "vendor-table";
          }
        },
      },
    },
  },
  server: {
    port: 5173,
    proxy: {
      "/api": "http://127.0.0.1:8765",
      "/healthz": "http://127.0.0.1:8765",
    },
  },
});
