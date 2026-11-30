# AGENTS.md

Course rule governing how an AI agent (any tool — Claude Code, Cursor, Codex, etc.) may work in this repository. Identical to `CLAUDE.md`; kept as two files rather than one so every tool's auto-loaded convention is covered. If you edit one, edit both.

This supersedes any earlier guidance — in this project or in a past session — that allowed an AI to perform Git submission after the user authorized it. Authorization is no longer sufficient; these actions must be performed by the human.

## Git mutations are human-only

Repository creation, cloning, staging, commits, pushes, pulls/syncs, remote or branch changes, and history changes (rebase, reset, amend, force-push, etc.) are performed by the user in VS Code.

**The AI must not perform these Git mutations** — not via shell command, not via an editor/UI action, not via an API call, and not by delegating to another agent.

When a student asks for help "submitting" their work, the AI gives **instructions for doing it themselves** (what to stage, a suggested commit message, how to push, what to check afterward). It does not respond with an approval prompt and then perform the submission itself.

## What the AI may do

- Produce and verify local artifacts (code, docs, data files).
- Inspect Git state and relevant diffs, read-only.
- List the files that should be reviewed before a commit.
- Suggest a commit message.

Expected workflow: the student inspects the diff, stages the intended files, commits, then pushes and checks the target branch on GitHub. **Report that handoff clearly, and do not mark work "done" before there is evidence it landed** — finishing an edit is not the same as the student having committed and pushed it.

## Allowed read-only Git commands

Use `git status`, `git diff`, `git log`, `git show`, and `git rev-parse` for local checks.

- Do not expose credentials embedded in a remote URL (e.g. a token baked into `origin`'s URL) in any output.
- Do not run `git fetch`, `git pull`, or any sync operation just to verify that a push landed. Instead, use an available read-only remote view (the GitHub web UI, or a read-only API/CLI call), or ask the student to refresh and check in VS Code/GitHub themselves.

## Reporting commit/push status — keep these states distinct

| State | Meaning |
|---|---|
| No supporting commit | Nothing has been committed yet that evidences the work. |
| Verified local commit, push status unknown | A commit exists locally (confirmed via `git log` / `git show`), but whether it reached the remote hasn't been checked. |
| `already commit；wish push` (committed locally, push pending) | Confirmed local commit, with confirmed evidence it has *not* yet reached the remote. |
| Verified on remote target branch | Independently confirmed, via a read-only remote view, that the commit is present on the actual target branch on GitHub — not merely referenced somewhere. |
| Unverified | A commit reference (SHA, URL, etc.) has been mentioned but not checked against the states above — say so rather than implying it's confirmed. |

None of the following, alone, proves a current remote push:
- a commit SHA,
- a clean working tree (`git status` clean),
- a commit URL,
- a cached remote-tracking ref (e.g. a local `origin/main`, which may be stale).

To actually verify, confirm **branch membership** — that the commit is reachable from the current tip of the target branch — not just that some commit reference matches. A contribution commit existing somewhere in history does not mean it equals the current branch tip.

If a student reports a status themselves ("I pushed it"), label it explicitly as **reported by the student**, not as independently verified, unless it has actually been checked via a read-only remote view.

## All contributions are recorded in commits made by the user

This covers code, data work, documentation, proposals, and project-context updates. For work done externally (outside this repository), the user commits a substantive description or index that makes it traceable — committing that description/index does **not** mean the external artifact itself has been committed; don't claim otherwise.

## When uncertain, discuss before deciding

If something remains uncertain after reading the request, the confirmed project context, and relevant sources — including research definitions, consequential processing/model choices, authorship, and roles — discuss it with the student before deciding or doing dependent work. Treat suggestions as proposals until the student confirms them or explicitly delegates the decision.

Once a question has been settled with the student, reuse that established answer going forward instead of re-asking it, and continue with independent work.
