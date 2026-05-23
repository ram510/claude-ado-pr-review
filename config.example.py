# config.example.py — Copy this file to config.py and fill in your values.
# config.py is gitignored and never committed.
#
# All values here can also be provided as environment variables (shown in comments).
# Environment variables take precedence over this file.

# ── Azure DevOps ──────────────────────────────────────────────────────────────

ADO_ORG = "YOUR_ADO_ORG"
# The organisation slug from your ADO URL: https://dev.azure.com/<org>
# Env var: ADO_ORG

ADO_PROJECT = "YOUR_ADO_PROJECT"
# The ADO project that contains your repositories.
# Env var: ADO_PROJECT

# ── Repositories to watch ─────────────────────────────────────────────────────
# Add one entry per repo. Each repo must have:
#   name  — the repository name in ADO (used for display and git -C paths)
#   id    — the repository GUID (find it in ADO: Project Settings → Repos → <repo> → Properties)
#   path  — path to the local git checkout, relative to this file's directory
#           (leave blank / omit to skip local git operations for that repo)

REPOS = [
    {
        "name": "my-backend",
        "id":   "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
        "path": "my-backend",
    },
    {
        "name": "my-frontend",
        "id":   "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
        "path": "my-frontend",
    },
    # Add more repos here...
]

# ── Developer log (optional) ──────────────────────────────────────────────────
# If set, the review skill appends a per-author markdown entry after each review.
# Leave blank ("") to disable developer logging.
# Env var: DEV_LOG_DIR
#
# Within this directory, logs are written to:
#   <DEV_LOG_DIR>/<repo_folder>/<Author_Name>.md
# You define repo_folder in the SKILL.md (see skills/parallel-pr-review/SKILL.md).

DEV_LOG_DIR = ""
# Example: DEV_LOG_DIR = "/Users/yourname/Documents/team-logs"
