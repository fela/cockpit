#!/usr/bin/env bash
# Install the Playwright the browser checks load by default (tests/browser/playwright.cjs), pinned by
# tests/browser/shared-playwright, with its Chromium. It goes outside any checkout, so every worktree uses one copy.
# Safe to run again.
#
#   scripts/install-playwright.sh
set -euo pipefail

source=$(cd "$(dirname "$0")/../tests/browser/shared-playwright" && pwd)
target=$HOME/.local/share/cockpit-playwright

mkdir -p "$target"
cp "$source/package.json" "$source/package-lock.json" "$source/.npmrc" "$target/"
cd "$target"
npm ci --no-audit --no-fund
# The full build and the headless shell, into ~/.cache/ms-playwright.
./node_modules/.bin/playwright install chromium
echo "Playwright $(node -p 'require("./node_modules/playwright/package.json").version') is in $target."
