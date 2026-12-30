# Demo

`examples/demo.sh` runs siblint on two things, offline, in about a second:

1. **A small repository with an incomplete fix.** `shop/` is a toy shop backend.
   `incomplete-fix.patch` is the kind of patch a hurried author or a coding agent
   produces: it fixes the rounding of `tax()` and adds a `REFUNDED` order status with
   its e-mail subject. It leaves three other functions rounding the old way, and two
   places that enumerate the statuses without the new one. The script commits the
   repository, applies the patch to the working tree and runs `siblint check`,
   `siblint explain` and `siblint apply` on it.
2. **A real fix that needed a second commit.** `siblint bench case` unpacks one case of
   the benchmark corpus: the files of `vuejs/core` as they were before commit
   `862edfd91a2c`, and that commit as `seed.patch`. The commit changed a guard in one
   function of `definePropsDestructure.ts`; the same guard in a second function of that
   file was fixed two days later in `287bd999942e`. `siblint check` on the first commit
   reports exactly that second site.

```bash
pip install -e .
```

```bash
examples/demo.sh
```

The script needs `git`, `python3` and `siblint` on the `PATH`, writes only to a temporary
directory, and removes it when it ends.

What to look at in the output:

- Step 2 reports the two enumerations that lack `REFUNDED` (the parity analysis; no
  patch, because siblint cannot know what the missing entry should say) and the three
  `round(..., 2)` calls that the fix did not reach, each with the transplanted edit.
- It also reports candidates that are not siblings: `round(order.subtotal / 10)` counts
  loyalty points and is right as it is. siblint ranks it below the real ones and says
  why it matched; it does not know what the code means. An inline comment
  `# siblint: ignore` on that line, or its id in `.siblint-baseline.json`, silences it.
- `round(done / planned, 3)` is never reported as a full match: the pattern is the
  call that was rewritten, `round(<expr>, 2)`, and its literal `2` is part of it.
