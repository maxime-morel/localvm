# Demo app

A tiny HTTP service (Python standard library only), used to try localvm.

- Run the tests with `docker compose run --rm --build app python -m unittest -v`.
- Keep the standard library only: no new dependency.
- Every new route gets a test in `test_app.py`.
