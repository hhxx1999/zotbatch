# Contributing to zotbatch

Thank you for considering contributing to `zotbatch`!

## Development Setup

```bash
git clone https://github.com/hhxx1999/zotbatch.git
cd zotbatch
uv sync --extra dev
# Or with pip:
pip install -e ".[dev]"
```

## Quality Checks

Before opening a pull request, please ensure all checks pass:

```bash
ruff check src tests scripts
pytest
node --test zotero-bridge/test/bridge.test.js
python scripts/build_xpi.py
```

## Security & Architecture Guidelines

- Never add direct `zotero.sqlite` read/write mutations.
- Never hardcode API keys, personal file paths, or local tokens.
- Keep `zotero-bridge/` loopback-only (`127.0.0.1`) with Bearer authentication on all mutating routes.
- All new metadata providers must support injectable transports and include offline unit tests.
- Mutating Bridge routes must stay idempotent: the same `idempotencyKey` may never create a second Zotero item.
