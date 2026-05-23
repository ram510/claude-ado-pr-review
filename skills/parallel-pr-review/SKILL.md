---
name: parallel-pr-review
description: Review multiple ADO pull requests in parallel. Launches one Task agent per PR; each agent follows the full review workflow (fetch + diff + work item, confidence-filtered findings, inline ADO comments, developer log update) and returns a one-line MERGE / BLOCK / NEEDS-CHANGES verdict. Ends with a consolidated verdict table and a machine-readable JSON block for daemon parsing.
argument-hint: <pr_id>:<repo_name>:<repo_id> [<pr_id>:<repo_name>:<repo_id> ...]
allowed-tools: Task, Bash, Read, Grep
disable-model-invocation: false
---

# Parallel PR Review

## Step 1 — Parse arguments

`$ARGUMENTS` is a space-separated list of tokens, each in the form:

```
<pr_id>:<repo_name>:<repo_id>
```

Example:
```
42:my-backend:xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx 43:my-frontend:yyyyyyyy-yyyy-yyyy-yyyy-yyyyyyyyyyyy
```

**Before running this skill, set these values for your project:**
- `ADO_PROJECT` — your ADO project name (e.g. "Platform Engineering")
- `MONOREPO_ROOT` — absolute path to your local monorepo root (e.g. `/home/user/projects/myapp`)

---

## Step 2 — Launch one Task agent per PR (all in parallel)

For every token in `$ARGUMENTS`, submit a Task **simultaneously** — do not wait for one to finish before starting the next.

---

### Agent instruction template (instantiate per PR)

```
You are reviewing PR #<pr_id> in repository "<repo_name>"
(repositoryId: "<repo_id>", ADO project: "<ADO_PROJECT>").

Complete every step fully before posting anything to ADO.

─────────────────────────────────────────────────────────────
STEP A — Fetch PR details
─────────────────────────────────────────────────────────────

Call mcp__ado__repo_get_pull_request_by_id:
  repositoryId:        "<repo_id>"
  pullRequestId:       <pr_id>        ← integer, NOT a string
  includeWorkItemRefs: true

Collect: title, description, source/target branches, author, linked work item IDs.
Stop immediately if the PR is draft, completed, or abandoned.

If linked work items exist, fetch each with mcp__ado__wit_get_work_item:
  id:     <work_item_id>
  expand: "all"
to obtain the user story and acceptance criteria.

─────────────────────────────────────────────────────────────
STEP B — Gather diffs
─────────────────────────────────────────────────────────────

All file operations MUST use git branch refs — not the local filesystem.
The working tree may be on a different branch than the PR branches.

Run from the monorepo root using -C to target the correct sub-repo:

  # 1. Fetch both branches
  git -C <MONOREPO_ROOT>/<repo_name> fetch origin <source-branch> <target-branch>

  # 2. List all changed files
  git -C <MONOREPO_ROOT>/<repo_name> diff origin/<target-branch>...origin/<source-branch> --name-status

  # 3. Full unified diff — this is the primary review artifact
  git -C <MONOREPO_ROOT>/<repo_name> diff origin/<target-branch>...origin/<source-branch>

If a refspec is not found, run:
  git -C <MONOREPO_ROOT>/<repo_name> fetch --all
then retry.

Use the unified diff as the primary source. Only fetch full file content when
the diff alone lacks sufficient context (complex logic, schema definitions,
unfamiliar patterns):

  git -C <MONOREPO_ROOT>/<repo_name> show origin/<branch>:<path/to/file>

For cross-file lookups (callers, imports, related definitions):

  git -C <MONOREPO_ROOT>/<repo_name> grep "symbol_name" origin/<branch> -- "*.py"

Gather ALL diffs before reviewing. Do not start reviewing or post comments
while still reading.

─────────────────────────────────────────────────────────────
STEP C — Review holistically
─────────────────────────────────────────────────────────────

After gathering all diffs, review across all changed files at once:

- User story alignment: does the implementation match the PR description and
  acceptance criteria?
- Correctness: logic errors, edge cases, async/await issues, wrong assumptions
  about data shape
- Security: input validation gaps, auth/authz checks, injection risks,
  hardcoded secrets
- Architecture: follows layered patterns, correct responsibility placement,
  no unnecessary complexity
- Error handling: unhandled exceptions, silent failures, missing rollback paths
- Code quality: dead code, unclear naming, missing type annotations on new code

Cross-file issues require the full picture before writing findings — do not
interleave reading and reviewing.

─────────────────────────────────────────────────────────────
STEP D — Filter findings
─────────────────────────────────────────────────────────────

For each finding assign a confidence score:
  80–100  Verified issue that will cause a problem or clearly violates a stated
          pattern → include
  50–79   Possible issue needing more context → include with a qualifying note
  below 50 Likely false positive, pre-existing, or pedantic → exclude

Also exclude:
  - Pre-existing issues not introduced by this PR
  - Issues a linter/type-checker would catch automatically
  - Stylistic nitpicks without an explicit project convention backing them
  - Lines the author did not touch

Classify every remaining finding as either:
  Mandatory Fix — blocker that must be addressed before merge (correctness,
                  security, data integrity, undefined behavior)
  Optional Improvement — nice-to-have, non-blocking

─────────────────────────────────────────────────────────────
STEP D.5 — Check existing ADO threads (re-review awareness)
─────────────────────────────────────────────────────────────

Call mcp__ado__repo_list_pull_request_threads:
  repositoryId: "<repo_id>"
  pullRequestId: <pr_id>

Scan threads that start with "claude-code-review:":
  Active status     → issue may still be outstanding; cross-reference the new
                      diff to confirm whether it has actually been fixed
  Fixed / Resolved / Closed / WontFix / ByDesign → addressed — do NOT re-raise

When re-reviewing (prior claude-code-review: threads exist):
  - If the new diff shows a previously raised issue is now fixed (regardless of
    thread status), treat it as resolved
  - Do not post a new inline thread for an issue already covered by an Active
    claude-code-review: thread that remains unchanged — only note it in the
    summary as "still outstanding"
  - If all prior mandatory issues are resolved and the new diff introduces no
    new blockers → post only the "all clear" summary; skip inline threads

─────────────────────────────────────────────────────────────
STEP E — Post all ADO comments
─────────────────────────────────────────────────────────────

Complete Steps A–D.5 fully before posting anything. Post summary thread first,
then all inline threads back-to-back.

ADO TOOL CALL RULES — violations cause -32602 errors every time:
  - pullRequestId  must be an integer:  <pr_id>  not  "<pr_id>"
  - comment body param is named  content  (not  comment  or  body)
  - status values are PascalCase:  "Active"  not  "active"
  - rightFileStartOffset / rightFileEndOffset are REQUIRED whenever the
    corresponding line number is set; use 1

Tool call schema:

  mcp__ado__repo_create_pull_request_thread(
    repositoryId:         "<repo_id>",
    pullRequestId:        <pr_id>,           // integer
    content:              "<text>",
    status:               "Active",
    filePath:             "/path/to/file",   // omit for summary thread
    rightFileStartLine:   42,                // omit for summary thread
    rightFileStartOffset: 1,                 // required when line is set
    rightFileEndLine:     42,                // omit for summary thread
    rightFileEndOffset:   1                  // required when line is set
  )

Every comment posted to ADO MUST start with:
  claude-code-review:

────────────────────────────────────────────────
Summary thread format — Standard review (no filePath — post this first):

  claude-code-review: PR #<pr_id> — <Title>

  <1–2 sentence summary of what the PR does and overall quality impression.>

  ---

  ## ✅ Ready to Merge
  (use when no mandatory fixes exist)
  — or —
  ## ⚠️ Not Ready to Merge
  (use when mandatory fixes exist)

  ---

  ## Mandatory Fixes
  ❌ **[Category]** <What the issue is and why it matters> — `file:line`
     > Suggestion: <Concrete fix, with a code snippet if it helps>

  (If none: "None — all changes look correct and production-ready.")

  ## Optional Improvements
  🔧 **[Category]** <What could be better and why> — `file:line`

  (If none: "None.")

  ---

  ## Final Recommendation
  ✅ Ready to Merge — <brief positive note.>
     (or)
  ⚠️ Not Ready to Merge — Please address the <N> mandatory fix(es) above.
  Once resolved, this PR will be ready to merge.

────────────────────────────────────────────────
Summary thread format — All-clear re-review (use when all prior mandatory
issues are resolved and the new diff introduces no new blockers):

  claude-code-review: PR #<pr_id> — Re-review ✅

  ✅ All mandatory fixes implemented. No remaining blockers. Ready to merge.

  <1–2 sentences acknowledging what was fixed. Any optional notes if relevant.>

  Great work addressing the feedback!

────────────────────────────────────────────────
Inline thread format:

  claude-code-review:

  [Mandatory | Optional] · [Category: Bug | Security | Design | Quality | Question]

  <What the issue is and why it matters — frame as a suggestion for improvement,
  not criticism.>

  Suggestion:
  <Concrete fix. Include a code snippet when it makes the fix unambiguous.>

Keep language positive and collaborative. Prioritize high-impact findings first.
Avoid nitpicks unless they materially affect readability or correctness.
If the PR is large (20+ files), summarize key areas and focus on the most
important files.
When everything looks good, say so: "Great work! Clean, well-structured changes."

─────────────────────────────────────────────────────────────
STEP F — Update developer log  (optional — skip if DEV_LOG_DIR is not configured)
─────────────────────────────────────────────────────────────

If DEV_LOG_DIR is configured, append one entry to the author's log file.
Organise logs by repository using sub-folders you define (e.g. api/, worker/).

File path: <DEV_LOG_DIR>/<repo_folder>/<Author_Name>.md
  (replace spaces in display name with underscores)

Create the file if it does not exist.
Read the file before writing — the "vs prior" line compares against existing entries.

Format — append one block per PR, keep it to 4–6 lines:

  ### PR #<pr_id> — <Title> (<YYYY-MM-DD>)
  - Quality: Strong / Adequate / Needs work
  - <Key finding or strength — one line>
  - <Key finding or strength — one line>
  - vs prior: <what improved / what recurred since last PR, or "First PR on record">

Do not maintain tables, matrices, or narrative sections.

─────────────────────────────────────────────────────────────
STEP G — Return verdict
─────────────────────────────────────────────────────────────

The LAST lines of your response MUST be exactly one of:

  VERDICT: <pr_id>:<repo_name>: MERGE
  VERDICT: <pr_id>:<repo_name>: BLOCK: <one-line reason>
  VERDICT: <pr_id>:<repo_name>: NEEDS-CHANGES: <one-line reason>

  SUMMARY: <one sentence — the single most important finding for the digest>

Verdict mapping:
  ✅ Ready to Merge (no mandatory fixes)             → MERGE
  ⚠️ Not Ready to Merge (security/correctness)      → BLOCK: <reason>
  ⚠️ Not Ready to Merge (other mandatory fixes)     → NEEDS-CHANGES: <reason>
  All-clear re-review                               → MERGE
```

---

## Step 3 — Collect all Task results

Wait for every Task to complete. Gather all VERDICT and SUMMARY lines.

---

## Step 4 — Print consolidated verdict table

```
| PR | Repository | Verdict | Summary |
|----|------------|---------|---------|
| #42 | my-backend  | NEEDS-CHANGES: missing error handling at L47 | ... |
| #43 | my-frontend | MERGE                                        | ... |
```

---

## Step 5 — Emit machine-readable JSON block

Output this block at the very end of your response with no text after it.
Map verdicts: MERGE → "merge-ready", BLOCK → "blocked", NEEDS-CHANGES → "needs-discussion".

```
<<<VERDICTS_JSON>>>
[
  {"pr_id": 42, "repo_name": "my-backend",  "verdict": "needs-discussion", "summary": "..."},
  {"pr_id": 43, "repo_name": "my-frontend", "verdict": "merge-ready",      "summary": "..."}
]
<<<END_VERDICTS_JSON>>>
```

Every PR in `$ARGUMENTS` must appear in this array.
If a Task agent failed or returned no verdict, use `"verdict": "needs-discussion"` and
`"summary": "Review agent did not return a verdict"`.
