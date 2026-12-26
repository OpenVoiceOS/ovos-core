# Run the tests
<!-- agent-hint
covers: how to run the unit tests and the end-to-end tests, locally and on CI
source: .github/workflows/build_tests.yml, .github/workflows/ovoscope.yml, pyproject.toml (test extra)
generated: no
verify: python3 docs/check_examples.py
see: index.md
-->

This page tells you how to run the two test suites of `ovos-core`: the unit tests and the end-to-end tests.

## Example

```bash
sudo apt install swig libssl-dev portaudio19-dev libpulse-dev
uv venv
uv pip install --python .venv/bin/python --prerelease=allow -e ".[mycroft,plugins,skills-essential,test]"
.venv/bin/pytest test/unittests
.venv/bin/pytest test/end2end
```

## Steps

1. Install the system packages that CI installs.
2. Install the package with the extras that CI uses. The `test` extra installs ovoscope, the pipeline plugins that the tests load, and demo skills.
3. Run the unit tests in `test/unittests`.
4. Run the end-to-end tests in `test/end2end`. They use [ovoscope](https://github.com/OpenVoiceOS/ovoscope), which runs skills and the intent service on a bus in the test process and checks the messages.

## CI

| Workflow | Runs | Extras | On |
| :--- | :--- | :--- | :--- |
| `build_tests.yml` | `test/unittests` | `mycroft,plugins,skills-essential,test` | Push to `dev` and `master`, pull request to `dev` |
| `ovoscope.yml` | `test/end2end/`, with bus coverage | `test` | Push to `dev`, pull request to `dev` |

Other workflows check the locale files, the docs, the types, the licenses, the plugin entry points and the alpha constraints channel. See `.github/workflows/`.

## Rules for a test

- A regression test fails on the code before the fix and passes after it.
- All tests are in `test/`. There is no `tests/` directory.
- A test that replaces a function with a mock gives it only a value that the real function can return.

---
[← Performance metrics](performance-metrics.md) · [Home](index.md) · [Next →](prerelease-quirks.md)
