# Architecture

---

## System Overview

```
┌─────────────────────────────────────────────────────────────┐
│              Scheduler (launchd / cron)                     │
│          configurable schedule — e.g. every 3 hours         │
└────────────────────────┬────────────────────────────────────┘
                         │ spawns
                         ▼
┌─────────────────────────────────────────────────────────────┐
│              cron_pr_review.sh  (bash wrapper)              │
│  source ~/.zshenv  →  AZURE_DEVOPS_PAT, PATH                │
│  exec python3 pr_review_daemon.py                           │
└────────────────────────┬────────────────────────────────────┘
                         │
                         ▼
┌─────────────────────────────────────────────────────────────┐
│                 pr_review_daemon.py                         │
│                 (main orchestrator)                         │
└────────────────────────┬────────────────────────────────────┘
                         │
           ┌─────────────┼─────────────┐
           ▼             ▼             ▼
     PID lock check  load state   run_cycle()
     ~/.claude/       ~/.claude/
     *.pid            state.json
```

---

## run_cycle() — Main Flow

```
run_cycle()
     │
     ├─ 1. FETCH ACTIVE PRs  ─────────────────────────────────────────────┐
     │       ADO REST API  (direct HTTP — zero Claude tokens)             │
     │       GET /repositories/{id}/pullrequests?status=active            │
     │       For each configured repo in config.py                        │
     │       Returns: pr_id, repo, title, author, branches,               │
     │                lastMergeSourceCommit.commitId  ◄── exact SHA       │
     │                isDraft                                             │
     │       Auth: AZURE_DEVOPS_PAT (HTTP Basic / base64)                 │
     │                                                                    │
     ├─ 2. PRUNE closed/merged PRs from state                             │
     │       key = "{repo_name}:{pr_id}"                                  │
     │       Only prune from repos that responded successfully —           │
     │       network failures do NOT remove PRs from state               │
     │                                                                    │
     ├─ 3. SHA CHANGE DETECTION                                           │
     │       for each active PR:                                          │
     │         current_sha = API response lastMergeSourceCommit.commitId  │
     │         stored_sha  = state["prs"][key]["last_reviewed_sha"]       │
     │         current == stored  →  SKIP (no new commits)               │
     │         current != stored  →  queue for review                    │
     │         is_draft           →  SKIP                                │
     │                                                                    │
     └─ 4. PARALLEL REVIEW  (if queue non-empty)                          │
             review_prs_parallel(prs_to_review)                        ◄┘
```

---

## Parallel Review — Batch Dispatch

```
review_prs_parallel(prs_to_review)
     │
     │  Split into batches of MAX_PRS_PER_BATCH (default: 3)
     │
     ├─ Batch 1/N  ────────────────────────────────────────────────────┐
     │   claude --print "/parallel-pr-review                           │
     │       42:my-backend:uuid-...                                    │
     │       43:my-frontend:uuid-..."                                  │
     │   --mcp-config .mcp.json                                        │
     │   --dangerously-skip-permissions                                │
     │   timeout: 3600s (1 hour per batch)                             │
     │   retry: 3× (delays: 5s, 15s, 30s)                              │
     │                                                                 │
     │   Output parsed in 3 tiers:                                     │
     │     Tier 1: <<<VERDICTS_JSON>>> block        ← preferred        │
     │     Tier 2: VERDICT: id:repo: MERGE|...  line scan             │
     │     Tier 3: heuristic (SHA NOT stored → PR retries next cycle)  │
     │                                                                 │
     ├─ Batch 2/N  (same pattern)                                      │
     └─ Batch 3/N  (same pattern)                                     ◄┘

     State update per PR (only on Tier 1 or Tier 2):
       last_reviewed_sha  ← current_sha  (prevents re-review next cycle)
       verdict, summary, reviewed_at, author, title, branches
```

---

## /parallel-pr-review Skill — Per-PR Agent

```
/parallel-pr-review  42:my-backend:uuid  43:my-frontend:uuid
          │
          │  Skill: .claude/skills/parallel-pr-review/SKILL.md
          │
          └─ Launch Task agents SIMULTANEOUSLY (one per PR)
                    │
          ┌─────────┴──────────┐
          ▼                    ▼
    Agent: PR #42        Agent: PR #43
          │
    STEP A — Fetch PR
      mcp__ado__repo_get_pull_request_by_id
      mcp__ado__wit_get_work_item  (if work items linked)
          │
    STEP B — Gather Diffs
      git -C <MONOREPO_ROOT>/<repo> fetch origin <src> <tgt>
      git diff origin/<tgt>...origin/<src> --name-status
      git diff origin/<tgt>...origin/<src>        ← primary artifact
          │
    STEP C — Holistic Review
      · User story alignment
      · Correctness (logic, async, edge cases)
      · Security (auth gaps, injection, secrets)
      · Architecture (layering, responsibility)
      · Error handling
      · Code quality
          │
    STEP D — Confidence Filter
      ≥80   Verified issue          → include
      50–79 Possible, needs context → include with note
      <50   Likely false positive   → exclude
          │
    STEP D.5 — Re-review Awareness
      Check existing claude-code-review: ADO threads
      Active + issue still in diff  → still outstanding
      Active + issue fixed in diff  → acknowledge as resolved
      Resolved / Fixed / Closed     → do NOT re-raise
      All prior mandatories done    → post all-clear summary only
          │
    STEP E — Post ADO Comments
      Summary thread first (✅/⚠️ + Mandatory / Optional / Recommendation)
      Inline threads per new finding
          │
    STEP F — Developer Log  (optional)
      Append to per-author markdown log in DEV_LOG_DIR
          │
    STEP G — Return Verdict
      VERDICT: <pr_id>:<repo>: MERGE | BLOCK: reason | NEEDS-CHANGES: reason
      SUMMARY: one sentence

          └─── all agents finish ───┐
                                    ▼
                          Consolidated table
                          <<<VERDICTS_JSON>>> block
```

---

## State & Output Files

```
~/.claude/
├── pr-review-state.json     ← SHA tracking + verdicts per PR
├── pr-review-daemon.log     ← rotating, 5 MB × 3, structured log
└── pr-review-daemon.pid     ← PID lock (prevents concurrent runs)

<repo-root>/digests/
├── PR_Review_Digest_YYYY-MM-DD.md        ← daily digest (overwritten each cycle)
├── PR_Review_Failures.log                ← batch failure records
└── snapshots/
    └── PR_Review_Digest_YYYY-MM-DD_HH-MM.md  ← immutable per-cycle snapshot
```

---

## Error Handling

```
Batch failure (all 3 retry attempts fail):
  PRs logged to PR_Review_Failures.log
  SHAs not stored → auto-retry next cycle

Heuristic fallback (Tier 3 — malformed output):
  SHA not stored → PR auto-retries next cycle
  Failure recorded to PR_Review_Failures.log
  Prevents "silent skip" of PRs that were never actually reviewed

Partial ADO fetch failure (some repos timeout/DNS error):
  Affected repos logged as errors
  Other repos still fetched and processed
  PRs from failed repos retained in state (not pruned)

Full ADO fetch failure (all repos fail):
  Cycle skipped entirely
  State file untouched

Draft PR:
  Silently skipped every cycle
  Auto-reviewed when author publishes (removes draft status)
```

---

## Verdict Digest Format

```
PR_Review_Digest_YYYY-MM-DD.md
│
├── Summary table (counts by verdict)
├── ✅ Merge Ready    — PR list with title, repo, branch, author, date, summary
├── 🚫 Blocked        — same
└── 💬 Needs Discussion — same
```
