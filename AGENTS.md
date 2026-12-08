# Working in this repository

- At the start of a task, inspect `git status --short`. Carry over existing changes without resetting or staging them. Make routine changes in the current worktree.
- Temporary probes, reports, raw benchmarks, screenshots, and runnable experiments may be stored in a Git-ignored directory inside the repository. Keep these files out of Git. Functional reports default to `~/.mulimgviewer/test-reports`. Use `MULIMGVIEWER_TEST_REPORTS` to choose a separate location for an isolated run.
- Keep functional regressions in `auto_test_scripts/cases` and fixed fixtures in `auto_test_scripts/assets`. Add performance tools only when their inputs and outputs are reusable from the command line. Review the diff and untracked paths for the current task before handoff. If asked to commit, stage only the authorized changes and review `git diff --cached` before committing. If a file contains unrelated edits, stage only the relevant hunks.
- When changing the Chinese manual, update the affected entries in each translation catalog and run `python tools/build_translations.py --check-only` in the documentation environment.
