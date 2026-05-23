---
description: Review an Azure DevOps pull request as a senior engineer (lean, token-efficient)
argument-hint: [pr-number] [project] [repository] [repositoryId]
allowed-tools: Read, Grep, Glob, Task, Bash
disable-model-invocation: false
---

# ADO PR Review

Review PR **$ARGUMENTS** as a senior software engineer.

## Step 1 — Resolve ADO Settings

Parse `$ARGUMENTS` positionally: `[0]` = PR number (integer), `[1]` = project,
`[2]` = repository, `[3]` = repositoryId.
If not passed, read from `CLAUDE.md`. If still missing, ask.

## Step 2 — Fetch PR Details

Call `mcp__ado__repo_get_pull_request_by_id` with `repositoryId` and PR number
(integer, not string), `includeWorkItemRefs: true`.

Collect: title, description, source/target branches, author, linked work item IDs.
Stop if PR is draft, completed, or abandoned.

If linked work items exist, fetch with `mcp__ado__wit_get_work_item` (expand: "all")
for the user story and acceptance criteria.

## Step 3 — Gather Diffs

All file operations must use git branch refs — NOT the local filesystem. The
working tree may be checked out to a different branch than the PR branches.

```bash
git fetch origin <source-branch> <target-branch>

# Get full list of changed files
git diff origin/<target-branch>...origin/<source-branch> --name-status

# Get the unified diff for all changes — this is the primary review artifact
git diff origin/<target-branch>...origin/<source-branch>
```

Use the unified diff as your primary source. Only do
`git show origin/<branch>:<file>` for full file content when the diff alone
lacks sufficient context — for example: complex logic changes where you need to
see the full function, schema/model definitions, or unfamiliar patterns.

For cross-file lookups:
```bash
git grep "symbol_name" origin/<branch> -- "*.py"
```

Gather all diffs before reviewing. Do not review and post comments while still reading.

## Step 4 — Review

After gathering all diffs, review holistically across all changed files:

- **User story alignment**: Does the implementation match the PR description and acceptance criteria?
- **Correctness**: Logic errors, edge cases, async/await issues, incorrect assumptions about data shape
- **Security**: Input validation gaps, auth/authz checks, injection risks, hardcoded secrets
- **Architecture**: Follows existing layered patterns, correct responsibility placement, no unnecessary complexity
- **Error handling**: Unhandled exceptions, silent failures, missing rollback paths
- **Code quality**: Dead code, unclear naming, missing type annotations on new code

Cross-file issues require building the full picture before writing findings.

## Step 5 — Filter Findings

For each finding, assign a confidence score:
- **80–100**: Verified issue — include
- **50–79**: Possible issue needing context — include with a qualifying note
- **below 50**: Likely false positive, pre-existing, or pedantic — exclude

Also exclude: pre-existing issues not introduced by this PR, linter/typechecker-catchable
issues, stylistic nitpicks without explicit project convention backing, lines the author
did not touch.

Classify every remaining finding as:
- **Mandatory Fix** — blocker (correctness, security, data integrity, undefined behavior)
- **Optional Improvement** — nice-to-have, non-blocking

## Step 5.5 — Check Existing Threads (Re-review Awareness)

Call `mcp__ado__repo_list_pull_request_threads` with `repositoryId` and `pullRequestId`.

Scan threads that start with `claude-code-review:`:
- **Active** → cross-reference the new diff to confirm whether it's actually been fixed
- **Fixed / Resolved / Closed / WontFix / ByDesign** → addressed — do NOT re-raise

When re-reviewing (prior `claude-code-review:` threads exist):
- If the new diff shows a previously raised issue is now fixed → treat it as resolved
- Do not post a new inline thread for an issue already in an Active thread that remains unchanged — mention it in the summary as "still outstanding"
- If all prior mandatory issues are resolved and no new blockers → post only the "all clear" summary

## Step 6 — Post All Comments

Complete Steps 3–5.5 fully before posting anything. Post summary first, then
all inline threads back-to-back.

### ADO Tool Call Rules (violations cause -32602 errors)
- `pullRequestId`: integer, not string — `281` not `"281"`
- Comment body param is named `content`, not `comment` or `body`
- `status` values are PascalCase — `"Active"` not `"active"`
- `rightFileStartOffset` / `rightFileEndOffset`: required whenever the
  corresponding line number is set; use `1`

```
mcp__ado__repo_create_pull_request_thread(
  repositoryId: "<repositoryId>",
  pullRequestId: <number>,
  content: "<text>",
  status: "Active",
  filePath: "/path/to/file",       // optional, for inline comments
  rightFileStartLine: 42,          // optional
  rightFileStartOffset: 1,         // required when above is set
  rightFileEndLine: 42,            // optional
  rightFileEndOffset: 1            // required when above is set
)
```

### Prefix — every comment must start with:
```
claude-code-review:
```

---

### Summary Thread Format — Standard Review (no filePath — post first)

```
claude-code-review: PR #<N> — <Title>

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
```

---

### Summary Thread Format — All-Clear Re-review

```
claude-code-review: PR #<N> — Re-review ✅

✅ All mandatory fixes implemented. No remaining blockers. Ready to merge.

<1–2 sentences acknowledging what was fixed. Any optional notes if relevant.>

Great work addressing the feedback!
```

---

### Inline Comment Format

```
claude-code-review:

[Mandatory | Optional] · [Category: Bug | Security | Design | Quality | Question]

<What the issue is and why it matters — frame as a suggestion, not criticism.>

Suggestion:
<Concrete fix. Include a code snippet when it makes the fix unambiguous.>
```

Keep language positive and collaborative. Prioritize high-impact findings first.
Avoid nitpicks unless they materially affect readability or correctness.
For large PRs (20+ files), summarize key areas and focus on the most important files.
When everything looks good, say so: "Great work! Clean, well-structured changes."

## Step 7 — Update Developer Log  (optional — skip if DEV_LOG_DIR is not configured)

If a developer log directory is configured, append one entry to the author's log file.

File: `<DEV_LOG_DIR>/<repo_folder>/<Author_Name>.md`
(replace spaces with underscores; create if not exists; read before writing)

**Format — 4–6 lines per PR:**

```markdown
### PR #NNN — <Title> (<YYYY-MM-DD>)
- Quality: Strong / Adequate / Needs work
- <Key finding or strength — one line>
- <Key finding or strength — one line>
- vs prior: <what improved / what recurred, or "First PR on record">
```

Do not maintain tables, matrices, or narrative sections.
