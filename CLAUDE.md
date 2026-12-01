# spur-api

FastAPI service wrapping the Spur engine, with Postgres and arq/Redis. MIT
licensed and public.

- Environment: pip and setuptools, Python 3.11 or newer. Not uv.
- Install: `pip install -e ".[dev]"`. It takes spur from its `main` branch.
- Test: `pytest -q`. The tests need a real Postgres and Redis; see "Running
  tests" in README.md for the ports.
- Every schema change ships an Alembic migration that applies with
  `alembic upgrade head`.
