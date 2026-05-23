# macOS Scheduling with launchd

launchd is the recommended way to schedule the daemon on macOS. Unlike cron, launchd
user agents run within your login session, which means they have access to the macOS
Keychain — required for Claude Code's OAuth session.

---

## Why launchd instead of cron?

| | cron | launchd user agent |
|---|---|---|
| Keychain access | No | Yes |
| Runs when Mac wakes from sleep | No (misses slots) | Yes (fires missed slots on wake) |
| Login session env vars | No | Yes |
| Easy to debug | Harder | Easier (log to file) |

---

## Setup

### Step 1 — Put your PAT in `~/.zshenv`

`cron_pr_review.sh` sources `~/.zshenv` before starting the daemon.
This file is loaded by zsh in **all** contexts (interactive, non-interactive, launchd):

```bash
# ~/.zshenv  — do not add this to .zshrc (p10k will abort it without a TTY)
export AZURE_DEVOPS_PAT="your-pat-here"
```

### Step 2 — Create the plist

Copy the template and fill in your paths:

```bash
cp templates/com.example.pr-review-daemon.plist \
   ~/Library/LaunchAgents/com.yourcompany.pr-review-daemon.plist
```

Edit the file and replace:
- `REPLACE_WITH_ABSOLUTE_REPO_PATH` → absolute path to this repo (e.g. `/Users/yourname/projects/claude-ado-pr-review`)
- `REPLACE_WITH_YOUR_HOME_PATH` → your home directory (e.g. `/Users/yourname`)
- Adjust `Hour` values to your preferred schedule

### Step 3 — Load the agent

```bash
launchctl load ~/Library/LaunchAgents/com.yourcompany.pr-review-daemon.plist
```

Verify it loaded:
```bash
launchctl list | grep pr-review
```

### Step 4 — Test

Trigger an immediate run (optional):
```bash
launchctl start com.yourcompany.pr-review-daemon
```

Then tail the log:
```bash
tail -f ~/.claude/pr-review-daemon.log
```

---

## Managing the agent

```bash
# Unload (stops scheduling)
launchctl unload ~/Library/LaunchAgents/com.yourcompany.pr-review-daemon.plist

# Reload after editing the plist
launchctl unload ~/Library/LaunchAgents/com.yourcompany.pr-review-daemon.plist
launchctl load   ~/Library/LaunchAgents/com.yourcompany.pr-review-daemon.plist

# Trigger a manual run right now
launchctl start com.yourcompany.pr-review-daemon
```

---

## Troubleshooting

**Agent not firing on schedule:**
- Verify it's loaded: `launchctl list | grep pr-review`
- Check the launchd log: `cat ~/.claude/pr-review-launchd.log`
- Check the daemon log: `tail ~/.claude/pr-review-daemon.log`

**"Not logged in" error in the log:**
- Claude Code uses the macOS Keychain for its session. If you see this, ensure you're
  using a launchd **user agent** (in `~/Library/LaunchAgents/`, not
  `/Library/LaunchAgents/`). User agents run within your login session and can access
  the Keychain. System-level agents cannot.

**AZURE_DEVOPS_PAT not set:**
- Confirm it's in `~/.zshenv`, not `~/.zshrc` (zshrc requires a TTY and may be aborted
  by Powerlevel10k or similar prompts in non-interactive contexts).

**Runs fine at 8 AM but fires at 8:15 AM some days:**
- launchd fires missed calendar intervals when the Mac wakes from sleep. A slot that
  was missed while asleep fires shortly after wake.
