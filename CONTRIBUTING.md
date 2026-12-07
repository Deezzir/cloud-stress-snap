# Contributing

Follow the [Ubuntu Code of Conduct](https://ubuntu.com/community/code-of-conduct)
and sign the [Canonical contributor license agreement](https://ubuntu.com/legal/contributors).
For an enhancement, open an issue describing the use case before starting work.
For a vulnerability, use the [private reporting process](SECURITY.md).

## Check your changes

Run the lint, formatting, and type checks:

```sh
tox -e lint,typecheck
```

`tox -e format` applies formatting changes. Include unit tests for code changes
and functional or integration tests where applicable. When those suites are
present, run `tox -e unit` for `tests/unit` and `tox -e func` for `tests/func`.

## Submit a pull request

Work on a branch in your fork and [sign your commits](https://docs.github.com/en/authentication/managing-commit-signature-verification/signing-commits).
Open a pull request against `main`. Link the issue, describe what you verified,
and include documentation for changes to user-facing behavior.
