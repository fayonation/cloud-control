# Night Shift docs

- Repository overview: [`../README.md`](../README.md)
- Hybrid Agent Lab modes: [`../../README.md`](../../README.md)
- Shared manager skill: [`../skills/nightshift/SKILL.md`](../skills/nightshift/SKILL.md)
- Contract and limits: [`../config/lab.toml`](../config/lab.toml) and
  [`../policy/policy.toml`](../policy/policy.toml)
- Unit tests: `PYTHONPATH=src python3 -B -m unittest discover -s tests -q` from
  this `nightshift/` directory.

Run data, runtime state and recovered runs stay local and git-ignored under
`runs/` and `.runtime/`.
