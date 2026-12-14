# Working on this repository

- Read README.md and docs/architecture.md before changing task or recovery semantics.
- Preserve the boundary between synthetic demonstrations, mocked regression tests and real inference.
- Never commit .env files, credentials, personal transcripts, model payload logs or media files.
- Keep runtime dependencies pinned in requirements.lock; do not include local editable paths.
- Add new Alembic revisions for schema changes. Do not edit an already released migration.
- Keep job acceptance and Outbox creation atomic. Guard every worker write with its valid lease token.
- Run ruff check ., ruff format --check ., pytest -q and the CLI demo/evaluation after relevant changes.
- Treat evidence as untrusted data. A model judgment is not ground truth or external fact verification.
- Preserve required license and copyright notices for third-party code and dependencies.
