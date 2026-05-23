#!/bin/bash
# cron_pr_review.sh — Shell wrapper for scheduled invocations (cron / launchd).
#
# Cron and launchd don't source your shell profile, so PATH and env vars like
# AZURE_DEVOPS_PAT won't be set. This script loads them before invoking the daemon.
#
# See docs/setup.md for scheduling instructions.

# Load env vars from ~/.zshenv (sourced in all zsh contexts, including non-interactive)
# This is where AZURE_DEVOPS_PAT should live for cron/launchd compatibility.
source ~/.zshenv 2>/dev/null || true

# Attempt to source shell config for additional PATH entries (may abort early without TTY)
source ~/.zshrc 2>/dev/null || source ~/.bashrc 2>/dev/null || true

# Ensure standard tool locations are on PATH
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

# Change to the script's own directory so relative paths in config.py resolve correctly
cd "$(dirname "$0")"

exec python3 pr_review_daemon.py "$@"
