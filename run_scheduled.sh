#!/usr/bin/env bash
# Run the WordPress blog automation cycle on a schedule.
# Intended for cron. Runs from the project root so Settings() picks up .env.
set -euo pipefail

PROJECT_DIR="/Users/mozzaminamdar/Dev/wordpress-blog-automation"
cd "$PROJECT_DIR"

LOG_DIR="logs"
mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/automation-$(date +%Y%m%d).log"

# Default: create a DRAFT in WordPress (safe). Use --publish to go live.
exec .venv/bin/python -m app.main --run-cycle "$@" >> "$LOG_FILE" 2>&1
