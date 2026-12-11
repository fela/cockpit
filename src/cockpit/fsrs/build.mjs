import { build } from "esbuild";
import { readFile, readdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.dirname(fileURLToPath(import.meta.url));
const output = path.resolve(root, "../static");
const result = await build({
  absWorkingDir: root, entryPoints: ["entry.js"],
  outfile: path.join(output, "fsrs.js"),
  bundle: true, format: "iife", minify: true, target: ["es2022"],
  metafile: true, legalComments: "none",
  banner: { js: "// Generated from src/cockpit/fsrs/entry.js. Run npm ci && npm run build there.\n// Dependency notices: /static/fsrs.LICENSE.txt" },
});

// Keep every bundled dependency's complete license notice next to the minified bundle.
const packages = new Set();
for (const input of Object.keys(result.metafile.inputs)) {
  if (!input.startsWith("node_modules/")) continue;
  const parts = input.split("/");
  packages.add(parts.slice(0, parts[1].startsWith("@") ? 3 : 2).join("/"));
}
const notices = [];
for (const directory of [...packages].sort()) {
  const absolute = path.join(root, directory);
  const { name, version, license } = JSON.parse(await readFile(path.join(absolute, "package.json"), "utf8"));
  const files = (await readdir(absolute)).filter((name) => /^licen[sc]e(?:\.|$|-)/i.test(name)).sort();
  if (!files.length) throw new Error(`Missing license file for ${name}`);
  const texts = await Promise.all(files.map((file) => readFile(path.join(absolute, file), "utf8")));
  notices.push(`${name} ${version} (${license})\n${texts.join("\n")}`);
}
await writeFile(path.join(output, "fsrs.LICENSE.txt"), notices.join("\n---\n\n"));
