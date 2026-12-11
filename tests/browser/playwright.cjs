// The Playwright every browser check loads: PLAYWRIGHT_MODULE when set, else the copy scripts/install-playwright.sh
// installs, so a plain `node tests/browser/X.cjs` finds it from any checkout.
const fs = require("fs");
const os = require("os");
const path = require("path");

const SHARED = path.join(os.homedir(), ".local/share/cockpit-playwright/node_modules/playwright");

if (!process.env.PLAYWRIGHT_MODULE && !fs.existsSync(SHARED)) {
  throw new Error(`Playwright is not installed at ${SHARED}; run scripts/install-playwright.sh`);
}
module.exports = require(process.env.PLAYWRIGHT_MODULE || SHARED);
