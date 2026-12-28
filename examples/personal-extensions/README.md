# Personal extensions

Run the [Personal walkthrough](../../docs/src/content/docs/extensions.md) from the repository root. It uses a running personal service, the CLI and Python 3. The [integration test](../../tests/api/test_personal_extensions.py) exercises this graph on SQLite and PostgreSQL.

The poll item starts with 40. The first three modules read it and simulate two writes to reach 42. Only `write` receives the demo token. Supply 42 again in the confirmation event to see a passing evaluation. The last node records a simulated Confluence receipt. No provider access is needed.

After editing a module, use `shasum -a 256 examples/personal-extensions/*.py` to update its pin in the graph. Redeploy and install the modules and secret for the new version.
