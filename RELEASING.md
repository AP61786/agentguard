# Release process

AgentGuard is **not** published to PyPI or GitHub by automation in this repository.
Publishing requires an explicit decision by the maintainer.

## 1. Pre-flight checks

```bash
python -m pytest -q
python -m ruff check .
python -m ruff format --check .
```

All tests must pass. Do not release with a failing or skipped core test.

## 2. Update metadata

1. Bump `__version__` in `src/agentguard/__init__.py` (Hatchling reads it from there).
2. Move the `CHANGELOG.md` "Unreleased" notes into a dated version section.
3. Confirm `README.md` still matches the public API.

## 3. Build

```bash
python -m build
```

This produces `dist/agentguard-<version>.tar.gz` and
`dist/agentguard-<version>-py3-none-any.whl`.

## 4. Inspect the artifacts

```bash
python -m zipfile -l dist/agentguard-<version>-py3-none-any.whl
tar -tzf dist/agentguard-<version>.tar.gz
```

Verify:

- `agentguard/py.typed` is included.
- No `*.db`, `*.db-wal`, `*.db-shm`, `.env`, or test database files are included.
- No local virtual environment or build cache is included.
- The wheel contains only `agentguard/` (plus distribution metadata).

## 5. Install into a clean environment

```bash
python -m venv /tmp/agentguard-release-venv
/tmp/agentguard-release-venv/bin/pip install dist/agentguard-<version>-py3-none-any.whl
/tmp/agentguard-release-venv/bin/python -c "import agentguard; print(agentguard.__version__)"
/tmp/agentguard-release-venv/bin/python examples/basic_usage.py
```

On Windows, use `.venv\Scripts\python.exe` equivalents.

Also install from the sdist in a second clean environment to verify the build backend
works from source.

## 6. Tag and publish (only with maintainer approval)

```bash
git tag -a v<version> -m "AgentGuard <version>"
git push origin main --tags
```

Create a GitHub release from the tag, attach the sdist and wheel, and paste the
changelog section. Publish to PyPI only after the GitHub release artifacts have been
verified:

```bash
python -m twine upload dist/*
```

## 7. Post-release

- Verify `pip install agentguard` in a fresh environment.
- Open a follow-up issue for anything deferred from the release.
- Never delete a published release artifact; publish a new patch version instead.
