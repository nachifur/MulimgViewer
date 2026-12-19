# Working in this repository

- At the start of a task, inspect `git status --short`. Carry over existing changes without resetting or staging them. Make routine changes in the current worktree.
- Temporary probes, reports, raw benchmarks, screenshots, and runnable experiments may be stored in a Git-ignored directory inside the repository. Keep these files out of Git. Functional reports default to `~/.mulimgviewer/test-reports`. Use `MULIMGVIEWER_TEST_REPORTS` to choose a separate location for an isolated run.
- `src/tests/` is the automated test suite. From the repository root, run `python src/tests/run_tests.py`. Keep regression cases in `src/tests/cases/`, fixed fixtures in `src/tests/assets/`, and performance scripts in `src/tests/performance/`. Add performance tools only when their inputs and outputs are reusable from the command line. Review the diff and untracked paths for the current task before handoff. If asked to commit, stage only the authorized changes and review `git diff --cached` before committing. If a file contains unrelated edits, stage only the relevant hunks.
- When changing the Chinese manual, update the affected entries in each translation catalog and run `python src/tools/build_translations.py --check-only` in the documentation environment.

## Desktop and Web parity

- When adding a feature or fixing a bug, check both the wx desktop and Web clients. For shared workflows, keep defaults, settings, user-facing terminology, validation, results and error recovery consistent. Prefer shared application logic where practical.
- Adapt controls and layout to each platform. If a platform constraint or an explicit product decision requires different behavior, explain the difference and its user impact in the handoff.
- Verify affected workflows in both clients using the same inputs. For shared behavior changes, add or update regression coverage in `src/tests/cases/test_frontend_parity.py` or the relevant client tests. Report any client you could not verify.

## Pre-commit checks

- Write text files as UTF-8 without a byte-order mark (BOM). Use LF line endings as required by .gitattributes. For files covered by the end-of-file fixer, leave exactly one final newline and no blank lines at the end. Translation catalogs (.po) are exempt from that hook.
- Keep requirements.txt files in the order enforced by requirements-txt-fixer. Run the hook after editing dependencies and keep the dependency constraints intact.
- Keep YAML lines within 80 characters under src/tools/config/.yamllint.yaml. Use folded scalars or split commands when wrapping, and check that the parsed values and command behavior stay the same.
- Before handoff, run git diff --check and pre-commit run --files followed by the paths changed or added in the task. When editing hooks or workflows, also run pre-commit run --all-files to match CI coverage. Use Python 3.10 or newer for the hooks. On Windows, put Git for Windows sh.exe on PATH for check-mailmap.
- If a hook modifies files, review its changes and rerun the relevant checks. An autofix run is complete when a subsequent run passes without further edits.
