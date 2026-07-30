# Contributing

CataclysmBBS is currently a private repository. Coordinate changes with the
repository owner before starting substantial work.

## Development setup

The runtime uses only the Python standard library. Python 3.11 or newer is
recommended.

```sh
git clone https://github.com/sundruid/CataclysmBBS.git
cd CataclysmBBS
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## Change requirements

1. Create a focused branch from `main`.
2. Keep the curses client compatible with terminals as small as 48×14.
3. Treat the OS peer username as authoritative; never accept a username from a
   client request.
4. Use parameterized SQL and preserve the service/database privilege boundary.
5. Do not log post bodies, private-message contents, SSH material, tokens, or
   upload chunks.
6. Add or update tests for behavior and access-control changes.
7. Update README, operations, security, or architecture documentation when a
   workflow or boundary changes.
8. Run the complete test suite before opening a pull request.

## Style

- Prefer clear standard-library code over new runtime dependencies.
- Keep UI commands consistent with the persistent first-letter footer.
- Make error messages actionable without exposing sensitive details.
- Use terse commits and explain operational impact in pull requests.
