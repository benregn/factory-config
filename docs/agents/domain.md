# Domain Docs

Read the following domain documentation before exploring relevant code:

- **`GLOSSARY.md`** at the repo root, if present.
- **`GLOSSARY-MAP.md`** at the root instead, if present; read the glossary for each relevant context.
- **`docs/adr/`** for decisions relevant to the area. If the repository later uses multiple contexts, also check context-scoped ADRs under `src/<context>/docs/adr/`.

If these files do not exist, proceed silently. Do not flag their absence or suggest creating them upfront; `/domain-modeling` creates them when terms or decisions are resolved.

## Layout

This is a single-context repo: one root `GLOSSARY.md` and `docs/adr/` for architecture decisions.

Use glossary vocabulary in issues, proposals, hypotheses, and tests. If a needed concept is missing, reconsider whether it is genuinely used or note the gap for `/domain-modeling`. If work contradicts an ADR, surface the conflict explicitly.
