# Releasing

## 1. Bump versions (they must agree)

| File | Field |
| :--- | :--- |
| `pyproject.toml` | `project.version` |
| `src/zotbatch/__init__.py` | `__version__` (importlib fallback) |
| `zotero-bridge/manifest.json` | `version` |

`zotero-bridge/manifest.json` is the XPI version source. `bootstrap.js` receives
`version` from Zotero and passes it to `ZotBatchBridge.start({ version })`
(`setVersion()` in `bridge-server.js`); there is no separate `PLUGIN_VERSION` constant.

## 2. Move the changelog

Promote `CHANGELOG.md` "Unreleased" items into a dated section. The release workflow uses
`--generate-notes`, so the changelog is for humans, not for automation. The generated
release body only lists merged PR titles — edit the release body afterwards when the
release needs a real explanation (install / upgrade / verification).

## 3. Verify locally before tagging

```bash
python -m pytest -q
node --test zotero-bridge/test/
ruff check src tests scripts
python scripts/build_xpi.py          # prints the full sha256 and reproducibility verdict
```

`build_xpi.py` writes a deterministic archive (fixed timestamps, fixed permissions, fixed
compression level). Two builds of the same commit must print identical `sha256`; if they do
not, do not publish the fingerprint.

## 4. Tag and publish

```bash
git tag -a v0.1.1 -m "zotbatch 0.1.1"
git push origin v0.1.1
```

The `release` workflow builds the `.xpi` on the tag, checks that the rebuild is byte-identical,
attaches `zotbatch-bridge.xpi` plus `SHA256SUMS.txt`, and creates the release if it is missing.
Users install the plugin from **Tools → Plugins → Install Plugin From File…** without needing
Python at all.

## 5. Publish to PyPI (trusted publishing, no API token in the repo)

One-time setup on <https://pypi.org/manage/account/publishing/>: add a trusted publisher for
`hhxx1999/zotbatch`, workflow `release.yml`, environment `pypi`. Then add this job to
`release.yml`:

```yaml
  publish:
    needs: package
    runs-on: ubuntu-latest
    environment: pypi
    permissions:
      id-token: write
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: python -m pip install build && python -m build
      - uses: pypa/gh-action-pypi-publish@release/v1
```

After the first successful upload, add the PyPI badge to both READMEs:

```markdown
[![PyPI](https://img.shields.io/pypi/v/zotbatch)](https://pypi.org/project/zotbatch/)
```

Do not add that badge before the package exists — a badge that 404s is worse than no badge.
