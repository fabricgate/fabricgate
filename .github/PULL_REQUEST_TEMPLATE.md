## Summary

<!-- What this pull request changes and why. One purpose per pull request. -->

## Related issue

<!-- "Closes #123", for issues in this repository only. Describe a server-side dependency in words. -->

## How it was verified

<!-- Commands you ran and their output. -->

## Checklist

- [ ] The title follows Conventional Commits (`feat(cli): ...`, `fix(sdk): ...`, `docs: ...`)
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] `uv run mypy src` passes
- [ ] `uv run pytest -q` passes, with tests added or updated for the change
- [ ] For a contract change: schemas regenerated and `docs/contracts/CHANGELOG.md` updated
- [ ] No secrets, tokens or personal data in tests, fixtures or CI
