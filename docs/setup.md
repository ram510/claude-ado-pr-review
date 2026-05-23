# Setup Guide

Autonomous daemon that polls Azure DevOps every 180 minutes for active PRs, runs
`/review-pr-lean` on any PR with new commits, posts structured review comments directly
to ADO, and writes a categorised daily digest.

---

## Prerequisites

### 1. Claude Code CLI

Install and log in:
```bash
claude --version      # must be ≥ 1.x
claude               # complete OAuth login if prompted
```

### 2. Azure DevOps PAT

Create a Personal Access Token at:
`https://dev.azure.com/<your-org>/_usersSettings/tokens`

Required scopes:
- **Code** — Read
- **Pull Request Threads** — Read & Write
- **Work Items** — Read

Set it in your environment. For cron/launchd compatibility, add it to `~/.zshenv`
(sourced in all shell contexts, including non-interactive):

```bash
# ~/.zshenv
export AZURE_DEVOPS_PAT="your-pat-here"
```

Verify:
```bash
echo $AZURE_DEVOPS_PAT    # must be non-empty
```

### 3. ADO MCP Server

The review skills use the Azure DevOps MCP server. Create `.mcp.json` in this repo:

```json
{
  "mcpServers": {
    "ado": {
      "command": "npx",
      "args": ["@azure-devops/mcp", "<your-org>", "-a", "envvar"],
      "env": {
        "ADO_MCP_AUTH_TOKEN": "${AZURE_DEVOPS_PAT}",
        "MAX_RESPONSE_SIZE": "50000"
      }
    }
  }
}
```

### 4. Local repository checkouts

The daemon reads git diffs directly from local checkouts. For each repository in your
`config.py`, a local checkout must exist at the configured `path`.

---

## Configuration

Copy the example config and fill in your values:

```bash
cp config.example.py config.py
```

Edit `config.py`:

```python
ADO_ORG     = "MyCompany"
ADO_PROJECT = "Platform Engineering"

REPOS = [
    {"name": "my-backend",  "id": "uuid-from-ado", "path": "my-backend"},
    {"name": "my-frontend", "id": "uuid-from-ado", "path": "my-frontend"},
]

DEV_LOG_DIR = ""   # optional — leave blank to disable
```

**Finding a repository ID:** ADO → Project Settings → Repos → select repo →
the UUID is in the browser URL.

---

## Install the Claude Code skills

Copy the skill files into your Claude Code skills directory:

```bash
# Project-level skill (recommended — lives alongside the daemon)
mkdir -p .claude/skills/parallel-pr-review
cp skills/parallel-pr-review/SKILL.md .claude/skills/parallel-pr-review/

# Global skill (available from any project)
mkdir -p ~/.claude/skills/review-pr-lean
cp skills/review-pr-lean/SKILL.md ~/.claude/skills/review-pr-lean/
```

Then **edit both installed SKILL.md files** and replace the two placeholders:
- `<ADO_PROJECT>` → your ADO project name
- `<MONOREPO_ROOT>` → absolute path to this repo on your machine

---

## Quick test

```bash
# Check configuration and state (empty on first run)
python3 pr_review_daemon.py --status

# Review a single specific PR (verifies the full pipeline end-to-end)
python3 pr_review_daemon.py --pr 42 --repo my-backend

# Run one full poll cycle
python3 pr_review_daemon.py

# Regenerate today's digest from state without hitting ADO
python3 pr_review_daemon.py --digest
```

---

## State file

`~/.claude/pr-review-state.json` tracks the last reviewed commit SHA per PR.
A PR is only re-reviewed when its `lastMergeSourceCommit.commitId` changes.

```json
{
  "prs": {
    "my-backend:42": {
      "pr_id": 42,
      "repo_name": "my-backend",
      "title": "feat: add payment service",
      "author": "Jane Smith",
      "source_branch": "feature/payments",
      "last_reviewed_sha": "a1b2c3d4...",
      "last_reviewed_at": "2026-01-01T09:00:00+00:00",
      "verdict": "needs-discussion",
      "summary": "Missing error handling on payment gateway timeout."
    }
  },
  "last_run": "2026-01-01T09:00:00+00:00"
}
```

Force a re-review of a specific PR:
```bash
python3 -c "
import json, pathlib
f = pathlib.Path.home() / '.claude/pr-review-state.json'
s = json.loads(f.read_text())
s['prs']['my-backend:42']['last_reviewed_sha'] = ''
f.write_text(json.dumps(s, indent=2))
print('Done — PR will be re-reviewed on next cycle')
"
```

---

## Daily digest

Written to `digests/PR_Review_Digest_YYYY-MM-DD.md` after every cycle.

```bash
python3 pr_review_daemon.py --digest
```

| Verdict | Meaning |
|---------|---------|
| ✅ Merge Ready | No blocking issues — safe to merge |
| 🚫 Blocked | Critical/major issues that must be fixed first |
| 💬 Needs Discussion | Open questions or minor issues requiring attention |

---

## Scheduling

See [docs/macos-launchd.md](macos-launchd.md) for macOS launchd setup (recommended).

For Linux or simple cron:

```bash
chmod +x cron_pr_review.sh
crontab -e
```

Add (example: every 3 hours, 8 AM–11 PM):
```cron
0 8,11,14,17,20,23 * * * /absolute/path/to/cron_pr_review.sh
```

---

## Logs

| File | Contents |
|------|----------|
| `~/.claude/pr-review-daemon.log` | Full structured log (rotating, 5 MB × 3) |
| `~/.claude/pr-review-daemon.pid` | PID lock — prevents concurrent runs |
| `~/.claude/pr-review-state.json` | Persistent PR state and SHA tracking |
| `digests/PR_Review_Digest_YYYY-MM-DD.md` | Daily digest |
| `digests/PR_Review_Failures.log` | Batch failure records |

---

## Failure modes

| Failure | Behaviour |
|---------|-----------|
| ADO API timeout (fetch) | Per-repo error logged; other repos still fetched; affected repo PRs retained in state |
| All repo fetches fail | Cycle skipped entirely — state unchanged |
| Rate limit / API error | Retry 3× with 5 → 15 → 30 s backoff |
| Review output malformed (no structured verdict) | Heuristic fallback applied; SHA **not** stored; PR auto-retries next cycle |
| Claude process timeout (1 hour per batch) | Process group killed; batch failed; PRs retry next cycle |
| Duplicate run | PID lock prevents concurrent executions |
| Corrupt state file | State reset and rebuilt from next ADO poll |
| Draft PR | Silently skipped — reviewed automatically when marked ready |
