# Development

## Navigate with graphify first

`graphify-out/graph.json` is the code graph (rebuild with `graphify update .`).
Before reading source:

```sh
graphify def NAME
graphify callers NAME
graphify outline FILE
graphify query "how does the controller start a run"
```

Read only the lines those point to. `src/cloud_control/controller.py` is
about 2,900 lines; never read it whole. Keep the graph local; `graphify-out/`
is gitignored.
