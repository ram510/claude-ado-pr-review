# claude-ado-pr-review

An autonomous PR review daemon that polls Azure DevOps for active pull requests,
reviews each one using [Claude Code](https://claude.ai/code), posts structured
review comments directly to ADO, and writes a categorised daily digest.

Reviews run in parallel — one Claude Code agent per PR — and are triggered
automatically whenever new commits are pushed. Developers always see a clear
merge status (✅ Ready to Merge / ⚠️ Not Ready to Merge) and never receive the
same comment twice on already-resolved issues.

---

## How it works

```
Scheduler (launchd / cron)
    └── pr_review_daemon.py
            ├── Polls ADO REST API for active PRs (zero Claude tokens, exact SHAs)
            ├── Skips PRs with no new commits since last review
            └── Fans out to /parallel-pr-review skill
                    └── One Claude Code Task agent per PR
                            ├── Fetches PR details + work items from ADO
                            ├── Reads git diffs from local checkout
                            ├── Reviews: correctness, security, architecture, quality
                            ├── Checks existing ADO threads (avoids re-raising fixed issues)
                            ├── Posts structured review comment to ADO
                            └── Returns MERGE / BLOCK / NEEDS-CHANGES verdict
```

### Review comment format

Every review follows a consistent structure developers can scan at a glance:

```
claude-code-review: PR #42 — feat: add payment service

Adds Stripe integration with webhook handling. Code is clean and well-tested.

---

## ⚠️ Not Ready to Merge

---

## Mandatory Fixes
❌ **[Security]** Webhook signature is not verified before processing the event — `payments/webhooks.py:34`
   > Suggestion: Call `stripe.WebhookSignature.verify_header(payload, sig, secret)` before handling the event.

## Optional Improvements
🔧 **[Quality]** Consider extracting the retry logic into a shared utility — `payments/client.py:88`

---

## Final Recommendation
⚠️ Not Ready to Merge — Please address the 1 mandatory fix above. Once resolved, this PR will be ready to merge.
```

---

## Prerequisites

- **Claude Code CLI** — installed and logged in (`claude --version`)
- **Azure DevOps** account with a PAT (scopes: Code Read, Pull Request Threads Read & Write, Work Items Read)
- **Python 3.9+**
- **Local git checkouts** of the repositories you want to review
- **Node.js** (for the ADO MCP server: `npx @azure-devops/mcp`)

---

## Quick start

```bash
# 1. Clone this repo
git clone https://github.com/ram510/claude-ado-pr-review
cd claude-ado-pr-review

# 2. Configure
cp config.example.py config.py
# Edit config.py — set ADO_ORG, ADO_PROJECT, and REPOS

# 3. Create .mcp.json with your ADO org
cat > .mcp.json << 'EOF'
{
  "mcpServers": {
    "ado": {
      "command": "npx",
      "args": ["@azure-devops/mcp", "<YOUR_ADO_ORG>", "-a", "envvar"],
      "env": {
        "ADO_MCP_AUTH_TOKEN": "${AZURE_DEVOPS_PAT}",
        "MAX_RESPONSE_SIZE": "50000"
      }
    }
  }
}
EOF

# 4. Install the Claude Code skills
mkdir -p .claude/skills/parallel-pr-review
cp skills/parallel-pr-review/SKILL.md .claude/skills/parallel-pr-review/
mkdir -p ~/.claude/skills/review-pr-lean
cp skills/review-pr-lean/SKILL.md ~/.claude/skills/review-pr-lean/
# Edit both installed SKILL.md files: replace <ADO_PROJECT> and <MONOREPO_ROOT>

# 5. Set your PAT
echo 'export AZURE_DEVOPS_PAT="your-pat-here"' >> ~/.zshenv
source ~/.zshenv

# 6. Test a single PR
python3 pr_review_daemon.py --pr 42 --repo my-backend

# 7. Run a full cycle
python3 pr_review_daemon.py
```

---

## Scheduling

### macOS (recommended — launchd)

See [docs/macos-launchd.md](docs/macos-launchd.md) for full instructions.

```bash
cp templates/com.example.pr-review-daemon.plist \
   ~/Library/LaunchAgents/com.yourcompany.pr-review-daemon.plist
# Edit the plist — fill in your paths and schedule
launchctl load ~/Library/LaunchAgents/com.yourcompany.pr-review-daemon.plist
```

### Linux / simple cron

```bash
chmod +x cron_pr_review.sh
crontab -e
# Add: 0 8,11,14,17,20,23 * * * /absolute/path/to/cron_pr_review.sh
```

### Continuous daemon mode

```bash
python3 pr_review_daemon.py --daemon
```

---

## CLI reference

```
python3 pr_review_daemon.py                   # one poll + review cycle
python3 pr_review_daemon.py --daemon          # loop every 180 min
python3 pr_review_daemon.py --pr 42 --repo my-backend   # review one PR
python3 pr_review_daemon.py --status          # show tracked PRs and verdicts
python3 pr_review_daemon.py --digest          # regenerate digest from state
python3 pr_review_daemon.py --debug           # verbose logging
```

---

## Key design decisions

**Direct ADO REST API for PR discovery** — the daemon fetches active PRs via HTTP
with your PAT instead of using Claude. This gives exact, deterministic commit SHAs
for change detection (no re-reviews unless new commits are pushed) and adds zero
token cost to the fetch step.

**SHA-based change detection** — each PR stores the `lastMergeSourceCommit.commitId`
after review. A PR is only re-reviewed when that SHA changes. Draft PRs are skipped
and reviewed automatically when published.

**Partial network failure resilience** — if fetching one repo times out, the other
repos are still fetched. PRs from the failed repo are retained in state (not pruned)
so they aren't falsely treated as closed/merged.

**Heuristic fallback never silently skips** — if the review skill's structured output
is missing (e.g. due to a mid-stream connection drop), the daemon records a failure
and leaves the SHA blank, guaranteeing the PR is retried next cycle rather than
silently marked as done.

**Re-review awareness** — before posting, each review agent checks existing ADO
threads. Already-resolved issues are never re-raised. If all mandatory issues are
fixed, the agent posts a concise "✅ All mandatory fixes implemented" message instead
of repeating the full review.

---

## File layout

```
claude-ado-pr-review/
├── pr_review_daemon.py              main orchestrator
├── cron_pr_review.sh                shell wrapper for scheduled runs
├── config.example.py                configuration template
├── .mcp.json                        ADO MCP server config (create from example above)
├── docs/
│   ├── setup.md                     full setup and configuration guide
│   ├── architecture.md              system diagrams and flow
│   └── macos-launchd.md             macOS scheduling guide
├── skills/
│   ├── parallel-pr-review/SKILL.md  parallel review skill (install to .claude/skills/)
│   └── review-pr-lean/SKILL.md      single-PR review skill (install to ~/.claude/skills/)
└── templates/
    └── com.example.pr-review-daemon.plist  launchd plist template
```

---

## Contributing

Issues and PRs are welcome. This tool is intentionally focused — PRs that extend it
to other CI/CD systems or SCM providers are especially appreciated.

---

## License

MIT
