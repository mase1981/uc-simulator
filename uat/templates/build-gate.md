# Gating the release build on UAT

The release `build.yml` of an integration must not build unless UAT passed. A reusable workflow cannot be
`needs:`-ed from another workflow file, so call it from `build.yml` itself as the first job and make every other job depend on it.

In `.github/workflows/build.yml`:

```yaml
jobs:
  uat:
    uses: mase1981/uc-simulator/.github/workflows/uat-reusable.yml@main

  check:
    needs: [uat]
    ...

  build:
    needs: [uat, check]
    ...
```

`docker` and `release` already depend on `build`, so they are gated transitively. Keep `uat.yml` (from `uat-caller.yml`)
for pull requests and branch pushes; the `uat` job in `build.yml` guards the push to `main` that drafts the release.

To pin the harness for a release, pass `with: { harness-ref: <tag or sha> }` and change `@main` to the same ref.

Optionally require the `uat / UAT` check in branch protection so a red UAT blocks merging to `main`.
