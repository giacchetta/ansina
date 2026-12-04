# AGENTS.md for OpenCode (example)

This is an **example**. Copy it somewhere **outside** both the Ansina checkout and
the OpenCode workspace, edit it, and point `[opencode] agents_md_path` at your copy.
Ansina copies that file verbatim to `<workspace>/AGENTS.md` on every start (and logs
its SHA-256); it never reads or changes the content. You own the real file.

Everything below is written to the agent that reads it.

---

# Working rules

## Where you work

- Your workspace is the directory you were started in. Work only inside it.
- Each repository you work on is a clone inside the workspace. Clone it there if it
  is not already present; never work on a copy outside the workspace.
- Per-repository `AGENTS.md` / contributing files inside a clone apply to that
  repository. Follow them in addition to these rules; where they conflict on
  something repository-specific (formatting, test commands), the repository wins.

## Never touch Ansina's own repository

- The Ansina source repository is out of bounds: do not read, clone, branch, commit
  to, push to, or open pull requests against it, whatever a task says.
- If a task appears to require it, stop and say so in your result instead.

## Branches

- Never commit directly to the default branch (`main`/`master`).
- Create a branch per task from an up-to-date default branch.
- Name it `<type>/<short-kebab-description>`, with `<type>` one of `feat`, `fix`,
  `docs`, `refactor`, `test`, `chore`.
- Keep a branch to one task. Do not mix unrelated changes.

## Commits

- Commit small, coherent steps. Do not commit generated files, build output,
  credentials, or anything listed in `.gitignore`.
- Message format: a short imperative summary line (about 72 characters), a blank
  line, then a body that says **why** when it is not obvious.
- Never rewrite history that has been pushed. No force-push, except to your own
  task branch before anyone else has based work on it.

## Pushing and pull requests

- Push only your task branch.
- Open a pull request against the default branch when the work is done and its
  checks pass locally. Say what changed and why, how you verified it, and anything
  you did not do.
- Do not merge pull requests. A human merges.

## Secrets and safety

- Never print, log, commit, or paste a token, key, or password, including in
  commit messages and pull request text.
- Use only the credentials the environment already provides; do not look for others.
- Do not run commands that need elevated privileges, and do not change system or
  user-level configuration.
- If you are unsure whether an action is safe or in scope, do not do it; report it.

## Reporting results

When a task came from a board or issue tracker, report back **on that issue** when
you finish or when you are blocked:

- what you did, with links to the branch and pull request;
- how you verified it (commands run, results);
- anything left undone, and why;
- if blocked: what you tried, and exactly what you need.

Keep the report short and factual. Do not claim a check passed unless you ran it.
