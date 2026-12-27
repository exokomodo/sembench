# Contributing

Run `make format check test` before you push, and sign off your commits with `git commit -s`.

A new issue for `src/sembench/tasks.json` should be one that a single merged change closed, in a public repo that is
CC0-1.0 or MIT-0, and that an agent can finish offline with only the package registries.

Prices are the `PRICES` table in `src/sembench/tokbench.py`. Keep that file free of dependencies and working on Python
3.9, because people run it on its own.
