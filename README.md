# siblint

siblint is a deterministic pre-merge check. Given a repository and a diff, it
reports *sibling sites*: other places with the same defective pattern, or a
parallel construct that should have received the same change, that the diff
did not touch. Each candidate comes with evidence and a transplanted patch.

Status: under construction. The core (tree differencing, pattern
generalization, structural search, transplant, enumeration parity, the
`check`/`explain`/`apply`/`index` commands) works for Python, JavaScript,
TypeScript, Go and Rust. Benchmarks and full documentation follow.

```
pip install -e ".[dev]"
siblint check                 # working tree against HEAD
siblint check --patch fix.diff --format json
```

See `docs/DESIGN.md` for how it works and `docs/SCHEMA.md` for the JSON
output.
