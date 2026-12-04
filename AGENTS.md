# Working in this repository

- At the start of a task, inspect `git status --short`. Carry over existing changes without resetting or staging them. Use a separate branch or worktree for independent changes and a reviewed checkpoint commit before switching work that depends on the current edits.
- Keep temporary probes, reports, raw benchmarks, screenshots, and runnable experiments outside the checkout. Functional reports default to `~/.mulimgviewer/test-reports`. Set `MULIMGVIEWER_TEST_REPORTS` to an external directory for isolated runs. Give performance probes an external output path.
- Keep functional regressions in `auto_test_scripts/cases` and fixed fixtures in `auto_test_scripts/assets`. Add performance tools only when their inputs and outputs are reusable from the command line. Review the diff and untracked paths for the current task before handoff. If asked to commit, stage explicit paths and review `git diff --cached --name-status`.
- After editing the Chinese manual, update all translated PO entries for the affected text. Before handoff, run `python tools/build_translations.py --check-only` in the documentation environment.
