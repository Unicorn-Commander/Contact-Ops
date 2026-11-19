import { readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import react from "@vitejs/plugin-react";
import { defineConfig, loadEnv, type Plugin } from "vite";

import { applySuitePlansUrl } from "./src/lib/suitePlansLink";

// public/ is copied verbatim, so the static welcome page's single plans link is
// pointed at the suite plans page (VITE_SUITE_PLANS_URL) after the build.
function suitePlansLink(plansUrl: string | undefined): Plugin {
  let outDir = "dist";
  return {
    name: "contact-ops-suite-plans-link",
    apply: "build",
    configResolved(config) {
      outDir = path.resolve(config.root, config.build.outDir);
    },
    closeBundle() {
      const file = path.join(outDir, "welcome", "index.html");
      writeFileSync(file, applySuitePlansUrl(readFileSync(file, "utf8"), plansUrl));
    }
  };
}

export default defineConfig(({ mode }) => ({
  plugins: [react(), suitePlansLink(loadEnv(mode, process.cwd(), "VITE_").VITE_SUITE_PLANS_URL)],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src")
    },
    // Force a SINGLE copy of three + the d3-force-3d layout. `three` and
    // `d3-force-3d` are direct deps AND deps of react-force-graph-3d; without
    // dedupe the bundle can end up with two instances, so the force layout the
    // 3D graph creates isn't the one its animation loop reads →
    // "Cannot read properties of undefined (reading 'tick')" → blank 3D graph.
    dedupe: ["three", "d3-force-3d", "react", "react-dom"]
  },
  server: {
    port: 5173,
    strictPort: false
  },
  build: {
    outDir: "dist",
    sourcemap: false,
    rollupOptions: {
      output: {
        manualChunks: {
          // Heavyweight runtime that's not needed on the auth gate
          motion: ["framer-motion"],
          virtual: ["@tanstack/react-virtual", "react-resizable-panels"],
          cmdk: ["cmdk"],
          // Radix is universally used; keep together
          radix: [
            "@radix-ui/react-avatar",
            "@radix-ui/react-dialog",
            "@radix-ui/react-dropdown-menu",
            "@radix-ui/react-select",
            "@radix-ui/react-switch",
            "@radix-ui/react-tabs",
            "@radix-ui/react-toast",
            "@radix-ui/react-label"
          ]
        }
      }
    }
  }
}));
