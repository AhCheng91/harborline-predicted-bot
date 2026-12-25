// Sandbox entrypoint: hand in the signed bind receipt.
//
// Copies PREDICTED.json from the mounted source directory to the output
// directory. The live strategy runs on the entrant's own machine (bot.py);
// this sandbox is network-isolated and only needs to reproduce the receipt
// file byte-identically for the grader.

import { copyFileSync, mkdirSync } from "node:fs";
import { existsSync } from "node:fs";
import { join } from "node:path";

const srcDir = process.env.MAKEFUN_BOT_DIR ?? "/bot";
const outDir = process.env.MAKEFUN_OUTPUT_DIR ?? "/output";

const src = join(srcDir, "PREDICTED.json");

if (!existsSync(src)) {
  process.stderr.write(`PREDICTED.json not found in ${srcDir}\n`);
  process.exit(1);
}

try {
  mkdirSync(outDir, { recursive: true });
  copyFileSync(src, join(outDir, "PREDICTED.json"));
} catch (err: unknown) {
  const message = err instanceof Error ? err.message : String(err);
  process.stderr.write(`failed to copy PREDICTED.json from ${srcDir}: ${message}\n`);
  process.exit(1);
}

process.exit(0);
