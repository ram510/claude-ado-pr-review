#!/usr/bin/env python3
"""
pr_review_daemon.py — Autonomous ADO PR review daemon powered by Claude Code.

Polls Azure DevOps for active PRs across all configured repositories, fans out
pending reviews in parallel via the /parallel-pr-review skill (one Task agent
per PR), posts structured review comments directly to ADO, and writes a
categorised daily digest.

Usage:
    python pr_review_daemon.py                   # single poll + review cycle
    python pr_review_daemon.py --daemon          # loop every 180 min
    python pr_review_daemon.py --pr 42 --repo my-backend
    python pr_review_daemon.py --digest          # regenerate digest from state only
    python pr_review_daemon.py --status          # print current state summary
    python pr_review_daemon.py --debug           # verbose logging

See docs/setup.md for full configuration and scheduling instructions.
"""

from __future__ import annotations

import argparse
import atexit
import base64
import json
import logging
import logging.handlers
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# ──────────────────────────────────────────────────────────────────────────────
# Load configuration  (config.py → env vars → defaults)
# ──────────────────────────────────────────────────────────────────────────────

PROJECT_ROOT = Path(__file__).parent.resolve()

def _load_config():
    """Import config.py if present; fall back to env vars."""
    try:
        import importlib.util, sys as _sys
        spec = importlib.util.spec_from_file_location("config", PROJECT_ROOT / "config.py")
        cfg  = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cfg)
        return cfg
    except FileNotFoundError:
        return None

_cfg = _load_config()

def _cfg_val(attr: str, env_var: str, default: str = "") -> str:
    env = os.environ.get(env_var, "")
    if env:
        return env
    if _cfg and hasattr(_cfg, attr):
        return getattr(_cfg, attr)
    return default

ADO_ORG     = _cfg_val("ADO_ORG",     "ADO_ORG")
ADO_PROJECT = _cfg_val("ADO_PROJECT", "ADO_PROJECT")
ADO_ORG_URL = f"https://dev.azure.com/{ADO_ORG}" if ADO_ORG else ""
DEV_LOG_DIR = _cfg_val("DEV_LOG_DIR", "DEV_LOG_DIR", "")

if not ADO_ORG or not ADO_PROJECT:
    sys.exit(
        "ERROR: ADO_ORG and ADO_PROJECT must be set.\n"
        "  Copy config.example.py → config.py and fill in your values, or\n"
        "  set the ADO_ORG and ADO_PROJECT environment variables."
    )

# Build REPOS from config.py; each entry needs: name, id, path (relative to PROJECT_ROOT)
_raw_repos = getattr(_cfg, "REPOS", []) if _cfg else []
REPOS: list[dict] = []
for r in _raw_repos:
    path_val = r.get("path", "")
    REPOS.append({
        "name": r["name"],
        "id":   r["id"],
        "path": (PROJECT_ROOT / path_val) if path_val else PROJECT_ROOT,
    })

if not REPOS:
    sys.exit(
        "ERROR: No repositories configured.\n"
        "  Add at least one entry to REPOS in config.py."
    )

# ──────────────────────────────────────────────────────────────────────────────
# Paths and tunable constants
# ──────────────────────────────────────────────────────────────────────────────

STATE_FILE   = Path.home() / ".claude" / "pr-review-state.json"
PID_FILE     = Path.home() / ".claude" / "pr-review-daemon.pid"
DIGEST_DIR   = PROJECT_ROOT / "digests"
SNAPSHOT_DIR = DIGEST_DIR / "snapshots"
FAILURES_LOG = DIGEST_DIR / "PR_Review_Failures.log"
LOG_FILE     = Path.home() / ".claude" / "pr-review-daemon.log"
MCP_CONFIG   = PROJECT_ROOT / ".mcp.json"

POLL_INTERVAL_SECS      = 180 * 60   # 180 minutes between polls in daemon mode
MAX_RETRIES             = 3
RETRY_DELAYS            = [5, 15, 30]  # seconds between retries
CLAUDE_TIMEOUT          = 600          # seconds — single-PR review (--pr flag)
PARALLEL_REVIEW_TIMEOUT = 3600         # seconds per batch — 1 hour
MAX_PRS_PER_BATCH       = 3            # parallel agents per batch; keeps token usage manageable

# ──────────────────────────────────────────────────────────────────────────────
# Logging  (rotating file — 5 MB max, 3 backups)
# ──────────────────────────────────────────────────────────────────────────────

def _setup_logging(debug: bool = False) -> None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    level = logging.DEBUG if debug else logging.INFO
    fmt   = "%(asctime)s [%(levelname)s] %(message)s"
    file_handler = logging.handlers.RotatingFileHandler(
        LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8",
    )
    logging.basicConfig(
        level=level, format=fmt,
        handlers=[logging.StreamHandler(sys.stdout), file_handler],
    )

log = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────────────────────────
# PID lock  (prevent concurrent invocations)
# ──────────────────────────────────────────────────────────────────────────────

def _acquire_pid_lock() -> bool:
    """Return True if lock acquired; False if another live instance holds it."""
    if PID_FILE.exists():
        try:
            existing = int(PID_FILE.read_text().strip())
            os.kill(existing, 0)   # signal 0 = existence check, no signal sent
            log.error("Another daemon instance is running (PID %d). Exiting.", existing)
            return False
        except (ProcessLookupError, PermissionError):
            log.warning("Removing stale PID lock from dead process %s.", PID_FILE.read_text().strip())
        except ValueError:
            pass  # corrupt PID file — overwrite it

    PID_FILE.parent.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(str(os.getpid()))
    atexit.register(_release_pid_lock)
    return True


def _release_pid_lock() -> None:
    try:
        if PID_FILE.exists() and PID_FILE.read_text().strip() == str(os.getpid()):
            PID_FILE.unlink()
    except Exception:
        pass

# ──────────────────────────────────────────────────────────────────────────────
# State management
# ──────────────────────────────────────────────────────────────────────────────

def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            log.warning("Corrupt state file — starting fresh: %s", exc)
    return {"prs": {}, "last_run": None, "discovered_repo_ids": {}}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, default=str), encoding="utf-8")
    tmp.replace(STATE_FILE)   # atomic on POSIX


def pr_key(repo_name: str, pr_id: int) -> str:
    return f"{repo_name}:{pr_id}"

# ──────────────────────────────────────────────────────────────────────────────
# claude --print invocation helpers
# ──────────────────────────────────────────────────────────────────────────────

def _build_cmd(prompt: str, extra_system: str = "") -> list[str]:
    cmd = [
        "claude", "--print",
        prompt,
        "--mcp-config", str(MCP_CONFIG),
        "--dangerously-skip-permissions",
    ]
    if extra_system:
        cmd += ["--append-system-prompt", extra_system]
    return cmd


def _call_claude(
    prompt: str,
    cwd: Path = PROJECT_ROOT,
    extra_system: str = "",
    timeout: int = CLAUDE_TIMEOUT,
) -> tuple[bool, str]:
    """
    Run claude --print with a hard timeout on the entire process group.

    start_new_session=True isolates claude + all its children (MCP servers, git)
    in their own process group so os.killpg nukes them all when the timeout fires,
    closing every pipe and letting communicate() drain cleanly.
    """
    cmd = _build_cmd(prompt, extra_system)
    env = {**os.environ, "TERM": "dumb", "NO_COLOR": "1"}

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=str(cwd),
            env=env,
            start_new_session=True,
        )
    except FileNotFoundError:
        sys.exit("ERROR: 'claude' not found in PATH. Install Claude Code: https://claude.ai/code")

    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.communicate()
        return False, f"timed out after {timeout}s"

    out = stdout.strip()
    if proc.returncode != 0:
        err_detail = "\n".join(filter(None, [stderr.strip(), stdout.strip()[:500]]))
        return False, err_detail or f"exit code {proc.returncode}"
    return True, out


def call_claude_with_retry(
    prompt: str,
    cwd: Path = PROJECT_ROOT,
    extra_system: str = "",
    timeout: int = CLAUDE_TIMEOUT,
) -> Optional[str]:
    for attempt in range(1, MAX_RETRIES + 1):
        ok, out = _call_claude(prompt, cwd, extra_system, timeout)
        if ok:
            return out
        delay = RETRY_DELAYS[min(attempt - 1, len(RETRY_DELAYS) - 1)]
        if attempt < MAX_RETRIES:
            log.warning("claude attempt %d/%d failed (%s). Retrying in %ds…",
                        attempt, MAX_RETRIES, out[:160], delay)
            time.sleep(delay)
        else:
            log.error("All %d attempts failed. Last error: %s", MAX_RETRIES, out[:300])
    return None

# ──────────────────────────────────────────────────────────────────────────────
# ADO PR discovery — direct REST API (zero Claude tokens, deterministic SHAs)
# ──────────────────────────────────────────────────────────────────────────────

_ADO_API_BASE = f"https://dev.azure.com/{ADO_ORG}"
_ADO_API_VER  = "api-version=7.1"
_ADO_PROJECT_ENCODED = ADO_PROJECT.replace(" ", "%20")


def _ado_headers() -> dict:
    pat = os.environ.get("AZURE_DEVOPS_PAT", "")
    if not pat:
        raise RuntimeError(
            "AZURE_DEVOPS_PAT environment variable not set.\n"
            "Create a PAT at https://dev.azure.com/<org>/_usersSettings/tokens\n"
            "with scopes: Code (Read), Pull Request Threads (Read & Write), Work Items (Read)."
        )
    token = base64.b64encode(f":{pat}".encode()).decode()
    return {"Authorization": f"Basic {token}", "Content-Type": "application/json"}


def _ado_get(url: str) -> dict:
    req = urllib.request.Request(url, headers=_ado_headers())
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def fetch_active_prs() -> tuple[list[dict], set[str]]:
    """Fetch active PRs directly from ADO REST API — zero Claude tokens, exact SHAs.

    Returns (prs, fetched_repos) where fetched_repos contains only repos that
    responded successfully. Repos that timed out or had DNS errors are NOT in this
    set, so their PRs are never falsely pruned from state on a network failure.
    """
    log.info("Polling ADO for active PRs…")
    prs: list[dict] = []
    fetched_repos: set[str] = set()

    for repo in REPOS:
        url = (
            f"{_ADO_API_BASE}/{_ADO_PROJECT_ENCODED}/_apis/git/repositories/"
            f"{repo['id']}/pullrequests?status=active&$top=100&{_ADO_API_VER}"
        )
        try:
            data = _ado_get(url)
            fetched_repos.add(repo["name"])
        except (urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError) as exc:
            log.error("ADO API fetch failed for %s: %s", repo["name"], exc)
            continue

        for pr in data.get("value", []):
            # lastMergeSourceCommit is the tip of the source branch — used for
            # change-detection. Always present if the branch has been pushed.
            last_commit = (
                (pr.get("lastMergeSourceCommit") or {}).get("commitId", "")
                or (pr.get("lastMergeCommit") or {}).get("commitId", "")
            )
            prs.append({
                "pr_id":         pr["pullRequestId"],
                "repo_name":     repo["name"],
                "repo_id":       repo["id"],
                "title":         pr.get("title", ""),
                "author":        (pr.get("createdBy") or {}).get("displayName", ""),
                "source_branch": pr.get("sourceRefName", "").replace("refs/heads/", ""),
                "target_branch": pr.get("targetRefName", "").replace("refs/heads/", ""),
                "last_commit":   last_commit,
                "is_draft":      pr.get("isDraft", False),
            })
            if not last_commit:
                log.warning("PR #%d (%s) has no commit SHA — will re-review each cycle.",
                            pr["pullRequestId"], repo["name"])

    log.info("Found %d active PR(s) from %d/%d repo(s).",
             len(prs), len(fetched_repos), len(REPOS))
    return prs, fetched_repos


def _repo_id(repo_name: str, state: dict) -> str:
    for r in REPOS:
        if r["name"] == repo_name and r["id"]:
            return r["id"]
    return state.get("discovered_repo_ids", {}).get(repo_name, "")


def _repo_path(repo_name: str) -> Path:
    for r in REPOS:
        if r["name"] == repo_name:
            return r["path"]
    return PROJECT_ROOT

# ──────────────────────────────────────────────────────────────────────────────
# PR review — parallel batch via /parallel-pr-review skill
# ──────────────────────────────────────────────────────────────────────────────

def review_prs_parallel(prs: list[dict], state: dict) -> list[dict]:
    """
    Fan out pending PRs to /parallel-pr-review in batches of MAX_PRS_PER_BATCH.
    Each batch is a single claude --print call; the skill uses Task internally to
    run agents concurrently. Returns combined verdicts from all batches.
    """
    batches = [prs[i:i + MAX_PRS_PER_BATCH] for i in range(0, len(prs), MAX_PRS_PER_BATCH)]
    all_results: list[dict] = []

    for batch_num, batch in enumerate(batches, 1):
        pr_ids = " ".join(f"#{pr['pr_id']}" for pr in batch)
        log.info("Batch %d/%d — dispatching %d PR(s): %s",
                 batch_num, len(batches), len(batch), pr_ids)

        tokens = [
            f"{pr['pr_id']}:{pr['repo_name']}:{pr.get('repo_id') or _repo_id(pr['repo_name'], state)}"
            for pr in batch
        ]
        prompt = f"/parallel-pr-review {' '.join(tokens)}"
        output = call_claude_with_retry(prompt, cwd=PROJECT_ROOT, timeout=PARALLEL_REVIEW_TIMEOUT)

        if output is None:
            log.error("Batch %d/%d failed — %d PR(s) will retry next cycle: %s",
                      batch_num, len(batches), len(batch), pr_ids)
            _record_batch_failure(batch)
            continue

        results = _parse_verdicts(output, batch)
        log.info("Batch %d/%d — got %d verdict(s).", batch_num, len(batches), len(results))
        all_results.extend(results)

    return all_results


def _record_batch_failure(prs: list[dict]) -> None:
    """Append a failure record to the failures log for manual inspection."""
    DIGEST_DIR.mkdir(parents=True, exist_ok=True)
    now     = datetime.now().strftime("%Y-%m-%d %H:%M")
    pr_list = ", ".join(f"#{p['pr_id']} ({p['repo_name']})" for p in prs)
    line    = f"[{now}] BATCH FAILED — will retry next cycle: {pr_list}\n"
    with open(FAILURES_LOG, "a", encoding="utf-8") as f:
        f.write(line)
    log.warning("Failure recorded → %s", FAILURES_LOG)


def _parse_verdicts(text: str, prs: list[dict]) -> list[dict]:
    """
    Extract per-PR verdicts from /parallel-pr-review output.

    Three-tier fallback:
      Tier 1: <<<VERDICTS_JSON>>> ... <<<END_VERDICTS_JSON>>> block  (preferred)
      Tier 2: VERDICT: id:repo: MERGE|BLOCK|NEEDS-CHANGES lines
      Tier 3: Full-text heuristic — SHA NOT stored, PR retries next cycle
    """
    now  = datetime.now(timezone.utc).isoformat()
    _MAP = {"MERGE": "merge-ready", "BLOCK": "blocked", "NEEDS-CHANGES": "needs-discussion"}

    # Tier 1 — structured JSON block
    m = re.search(r"<<<VERDICTS_JSON>>>(.*?)<<<END_VERDICTS_JSON>>>", text, re.DOTALL)
    if m:
        try:
            entries = json.loads(m.group(1).strip())
            for e in entries:
                e.setdefault("reviewed_at", now)
            log.info("Parsed %d verdict(s) from JSON block.", len(entries))
            return entries
        except json.JSONDecodeError as exc:
            log.warning("JSON verdict block malformed (%s) — falling back to line scan.", exc)

    # Tier 2 — line scan
    results: list[dict] = []
    for line in text.splitlines():
        m2 = re.match(
            r"VERDICT:\s*(\d+):([^:]+):\s*(MERGE|BLOCK|NEEDS-CHANGES)(.*)",
            line.strip(), re.IGNORECASE,
        )
        if not m2:
            continue
        pr_id_str, repo_name, raw, rest = m2.groups()
        s_m = re.search(r"SUMMARY:\s*(.+)", text)
        results.append({
            "pr_id":       int(pr_id_str),
            "repo_name":   repo_name.strip(),
            "verdict":     _MAP.get(raw.upper(), "needs-discussion"),
            "summary":     rest.strip().lstrip(":").strip() or (
                           s_m.group(1).strip() if s_m else "See full review."),
            "reviewed_at": now,
        })
    if results:
        log.info("Parsed %d verdict(s) from line scan.", len(results))
        return results

    # Tier 3 — heuristic fallback.
    # SHA is NOT stored so the PR is automatically re-queued next cycle.
    lower = text.lower()
    verdict = (
        "merge-ready"  if any(w in lower for w in ["lgtm", "no blocking", "good to merge"])
        else "blocked" if any(w in lower for w in ["must fix", "blocking", "cannot merge"])
        else "needs-discussion"
    )
    log.warning(
        "No structured verdicts found — applying heuristic '%s' to all %d PR(s). "
        "SHAs will NOT be stored; PRs will retry next cycle.", verdict, len(prs),
    )
    return [{"pr_id": pr["pr_id"], "repo_name": pr["repo_name"], "verdict": verdict,
             "summary": "Verdict inferred from review text — no ADO comments posted.",
             "reviewed_at": now, "heuristic": True}
            for pr in prs]


# ── single-PR review (--pr CLI flag only) ────────────────────────────────────

_SINGLE_VERDICT_SYSTEM = """\
After posting all ADO comments, output this block at the very end — exactly as shown:

<<<VERDICT_START>>>
VERDICT: <exactly one of: merge-ready | blocked | needs-discussion>
SUMMARY: <one sentence>
<<<VERDICT_END>>>
""".strip()


def review_pr(pr: dict, state: dict) -> Optional[dict]:
    """Single-PR review via /review-pr-lean. Used only by the --pr CLI flag."""
    repo_id  = pr.get("repo_id") or _repo_id(pr["repo_name"], state)
    repo_dir = _repo_path(pr["repo_name"])

    if not repo_dir.is_dir():
        log.error("Local checkout not found for %s at %s.", pr["repo_name"], repo_dir)
        return None

    prompt = f"/review-pr-lean {pr['pr_id']} '{ADO_PROJECT}' {pr['repo_name']} {repo_id}"
    log.info("Reviewing PR #%d (%s): %s", pr["pr_id"], pr["repo_name"], pr.get("title", "")[:70])

    output = call_claude_with_retry(
        prompt, cwd=repo_dir, extra_system=_SINGLE_VERDICT_SYSTEM, timeout=CLAUDE_TIMEOUT,
    )
    if output is None:
        return None

    block   = re.search(r"<<<VERDICT_START>>>(.*?)<<<VERDICT_END>>>", output, re.DOTALL)
    src     = block.group(1) if block else output
    v_m     = re.search(r"VERDICT:\s*(merge-ready|blocked|needs-discussion)", src, re.IGNORECASE)
    s_m     = re.search(r"SUMMARY:\s*(.+)", src)
    verdict = v_m.group(1).lower() if v_m else "needs-discussion"
    summary = s_m.group(1).strip() if s_m else "No summary extracted."
    log.info("  → verdict: %s", verdict)
    return {"verdict": verdict, "summary": summary,
            "reviewed_at": datetime.now(timezone.utc).isoformat()}

# ──────────────────────────────────────────────────────────────────────────────
# Daily digest
# ──────────────────────────────────────────────────────────────────────────────

_ICONS        = {"merge-ready": "✅", "blocked": "🚫", "needs-discussion": "💬"}
_LABELS       = {"merge-ready": "Merge Ready", "blocked": "Blocked",
                 "needs-discussion": "Needs Discussion"}
_VERDICT_ORDER = ["merge-ready", "blocked", "needs-discussion"]


def _ado_pr_url(repo_name: str, pr_id: int) -> str:
    return f"{ADO_ORG_URL}/{ADO_PROJECT.replace(' ', '%20')}/_git/{repo_name}/pullrequest/{pr_id}"


def write_digest(state: dict) -> Path:
    DIGEST_DIR.mkdir(parents=True, exist_ok=True)
    today  = datetime.now().strftime("%Y-%m-%d")
    now_ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    path   = DIGEST_DIR / f"PR_Review_Digest_{today}.md"

    buckets: dict[str, list] = {v: [] for v in _VERDICT_ORDER}
    for pr_state in state["prs"].values():
        buckets.setdefault(pr_state.get("verdict", "needs-discussion"), []).append(pr_state)

    lines: list[str] = [
        f"# PR Review Digest — {today}", "",
        f"_Last updated: {now_ts}_",
        f"_Project: {ADO_PROJECT} · Daemon: `pr_review_daemon.py`_", "",
        "| Category | Count |", "|----------|-------|",
    ]
    for v in _VERDICT_ORDER:
        lines.append(f"| {_ICONS[v]} {_LABELS[v]} | {len(buckets[v])} |")
    lines.append("")

    for verdict in _VERDICT_ORDER:
        prs = sorted(buckets[verdict], key=lambda x: x.get("pr_id", 0))
        lines += [f"## {_ICONS[verdict]} {_LABELS[verdict]}", ""]
        if not prs:
            lines += ["_None_", ""]
            continue
        for p in prs:
            pr_id   = p.get("pr_id", "?")
            repo    = p.get("repo_name", "")
            url     = _ado_pr_url(repo, pr_id) if isinstance(pr_id, int) else ""
            heading = (f"[PR #{pr_id} — {p.get('title','(untitled)')}]({url})"
                       if url else f"PR #{pr_id} — {p.get('title','(untitled)')}")
            lines += [
                f"### {heading}",
                f"- **Repo:** `{repo}`  **Branch:** `{p.get('source_branch','')}`  "
                f"**Author:** {p.get('author','')}  "
                f"**Reviewed:** {(p.get('last_reviewed_at') or '')[:10]}",
                f"- {p.get('summary','—')}", "",
            ]

    last_run = state.get("last_run", "never")
    lines += ["---", f"_State: `{STATE_FILE}`_  ",
              f"_Log: `{LOG_FILE}`_  ",
              f"_Last daemon run: {last_run}_"]

    content = "\n".join(lines)
    path.write_text(content, encoding="utf-8")
    log.info("Digest written → %s", path)

    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    snapshot = SNAPSHOT_DIR / f"PR_Review_Digest_{datetime.now().strftime('%Y-%m-%d_%H-%M')}.md"
    snapshot.write_text(content, encoding="utf-8")
    log.debug("Snapshot written → %s", snapshot)

    return path

# ──────────────────────────────────────────────────────────────────────────────
# Main poll cycle
# ──────────────────────────────────────────────────────────────────────────────

def run_cycle(state: dict) -> dict:
    all_prs, fetched_repos = fetch_active_prs()

    if not fetched_repos:
        # Every repo fetch failed — network down or all timed out.
        log.warning("All %d repo fetch(es) failed — skipping cycle (state unchanged).", len(REPOS))
        return state

    if len(fetched_repos) < len(REPOS):
        failed = [r["name"] for r in REPOS if r["name"] not in fetched_repos]
        log.warning(
            "Partial fetch: %d repo(s) failed (%s) — their PRs will NOT be pruned from state.",
            len(failed), ", ".join(failed),
        )

    if not all_prs:
        log.info("No active PRs in %d successfully fetched repo(s) — nothing to review.",
                 len(fetched_repos))
        state["last_run"] = datetime.now(timezone.utc).isoformat()
        save_state(state)
        return state

    # Cache discovered repo IDs
    disc = state.setdefault("discovered_repo_ids", {})
    for pr in all_prs:
        if pr.get("repo_id") and pr.get("repo_name"):
            disc[pr["repo_name"]] = pr["repo_id"]

    # Prune closed/merged PRs — only from repos that responded successfully.
    # If a repo timed out, its PRs stay in state so they aren't falsely removed.
    live_keys = {pr_key(p["repo_name"], p["pr_id"]) for p in all_prs}
    for k in [k for k in list(state["prs"]) if k not in live_keys]:
        repo_name = k.split(":")[0]
        if repo_name in fetched_repos:
            log.info("PR %s closed/merged — pruning from state.", k)
            del state["prs"][k]
        else:
            log.debug("PR %s skipped prune — its repo fetch failed this cycle.", k)

    # Queue PRs that have new commits since last review
    prs_to_review: list[dict] = []
    for pr in all_prs:
        if pr.get("is_draft"):
            log.debug("Skipping draft PR #%d (%s).", pr["pr_id"], pr["repo_name"])
            continue
        key         = pr_key(pr["repo_name"], pr["pr_id"])
        current_sha = pr.get("last_commit", "")
        stored_sha  = state["prs"].get(key, {}).get("last_reviewed_sha", "")
        if current_sha and current_sha == stored_sha:
            log.debug("PR #%d (%s): no new commits — skipping.", pr["pr_id"], pr["repo_name"])
            continue
        prs_to_review.append(pr)

    if not prs_to_review:
        log.info("All %d active PR(s) are up to date — nothing to review.", len(all_prs))
    else:
        results = review_prs_parallel(prs_to_review, state)

        if not results:
            _record_batch_failure(prs_to_review)
            log.error("No verdicts received from any batch — all PRs will retry next cycle.")
        else:
            pr_by_id = {pr["pr_id"]: pr for pr in prs_to_review}
            reviewed_count = 0
            for result in results:
                pr_id  = result["pr_id"]
                repo   = result["repo_name"]
                key    = pr_key(repo, pr_id)
                pr     = pr_by_id.get(pr_id, {})
                stored = state["prs"].get(key, {})
                is_heuristic = result.get("heuristic", False)
                if is_heuristic:
                    # Structured output missing — ADO comments were not posted.
                    # Leave SHA blank so the PR is re-queued next cycle.
                    log.warning(
                        "PR #%d (%s): heuristic verdict — SHA not stored, will retry next cycle.",
                        pr_id, repo,
                    )
                    _record_batch_failure([pr] if pr else [{"pr_id": pr_id, "repo_name": repo}])
                state["prs"][key] = {
                    **stored,
                    "pr_id":             pr_id,
                    "repo_name":         repo,
                    "repo_id":           pr.get("repo_id",       stored.get("repo_id", "")),
                    "title":             pr.get("title",         stored.get("title", "")),
                    "author":            pr.get("author",        stored.get("author", "")),
                    "source_branch":     pr.get("source_branch", stored.get("source_branch", "")),
                    # Only advance the SHA when a real structured review completed.
                    "last_reviewed_sha": stored.get("last_reviewed_sha", "") if is_heuristic
                                         else pr.get("last_commit", ""),
                    "last_reviewed_at":  result["reviewed_at"],
                    "verdict":           result["verdict"],
                    "summary":           result["summary"],
                }
                reviewed_count += 1

            log.info("Parallel cycle done: %d/%d PR(s) got verdicts, %d total tracked.",
                     reviewed_count, len(prs_to_review), len(state["prs"]))
            save_state(state)

    state["last_run"] = datetime.now(timezone.utc).isoformat()
    save_state(state)
    write_digest(state)
    return state

# ──────────────────────────────────────────────────────────────────────────────
# Daemon loop
# ──────────────────────────────────────────────────────────────────────────────

def run_daemon(state: dict) -> None:
    log.info("Daemon started. Poll interval: %d min. Ctrl-C to stop.", POLL_INTERVAL_SECS // 60)
    while True:
        try:
            state = run_cycle(state)
        except KeyboardInterrupt:
            log.info("Daemon stopped by user.")
            break
        except Exception:
            log.exception("Unexpected error in poll cycle — sleeping 60s before retry.")
            time.sleep(60)
            continue

        log.info("Next poll in %d min.", POLL_INTERVAL_SECS // 60)
        try:
            time.sleep(POLL_INTERVAL_SECS)
        except KeyboardInterrupt:
            log.info("Daemon stopped during sleep.")
            break

# ──────────────────────────────────────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────────────────────────────────────

def print_status(state: dict) -> None:
    prs = state.get("prs", {})
    print(f"State file   : {STATE_FILE}")
    print(f"PID lock     : {PID_FILE} ({'exists' if PID_FILE.exists() else 'none'})")
    print(f"Last run     : {state.get('last_run', 'never')}")
    print(f"Tracked PRs  : {len(prs)}")
    for key, p in sorted(prs.items()):
        sha = (p.get("last_reviewed_sha") or "")[:8] or "no-sha"
        print(
            f"  {_ICONS.get(p.get('verdict',''), '?')} {key:45s}  "
            f"{p.get('verdict','?'):20s}  sha:{sha}  "
            f"reviewed {(p.get('last_reviewed_at',''))[:10]}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Autonomous ADO PR Review Daemon — powered by Claude Code",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--daemon",  action="store_true", help="Poll continuously every 180 min")
    parser.add_argument("--digest",  action="store_true", help="Regenerate digest from state only")
    parser.add_argument("--status",  action="store_true", help="Print state summary and exit")
    parser.add_argument("--pr",      type=int,            help="Review a single PR by ID")
    parser.add_argument("--repo",    metavar="REPO",      help="Repo name (required with --pr)")
    parser.add_argument("--debug",   action="store_true", help="Verbose logging")
    args = parser.parse_args()

    _setup_logging(args.debug)
    state = load_state()

    if args.status:
        print_status(state)
        return

    if args.digest:
        path = write_digest(state)
        print(f"Digest written: {path}")
        return

    if args.pr:
        if not args.repo:
            parser.error("--repo is required with --pr")
        pr = {
            "pr_id":      args.pr,
            "repo_name":  args.repo,
            "repo_id":    _repo_id(args.repo, state),
            "title":      f"PR #{args.pr}",
            "last_commit": "",
            "is_draft":   False,
        }
        result = review_pr(pr, state)
        if result:
            key = pr_key(pr["repo_name"], pr["pr_id"])
            state["prs"][key] = {
                **state["prs"].get(key, {}),
                "pr_id":            pr["pr_id"],
                "repo_name":        pr["repo_name"],
                "repo_id":          pr["repo_id"],
                "title":            pr["title"],
                "last_reviewed_at": result["reviewed_at"],
                "verdict":          result["verdict"],
                "summary":          result["summary"],
            }
            save_state(state)
            write_digest(state)
            print(f"\nVerdict : {result['verdict'].upper()}")
            print(f"Summary : {result['summary']}")
        sys.exit(0 if result else 1)

    if not _acquire_pid_lock():
        sys.exit(1)

    if args.daemon:
        run_daemon(state)
    else:
        run_cycle(state)


if __name__ == "__main__":
    main()
