# 3. Hide examples on reverse-card questions

Status — Implemented. Package templates, reverse preview, note IDs and card counts are checked in `tests/test_preview.py`.

**Import check.** Anki's backend imported a package twice into a disposable collection. The forward, reverse and cloze card IDs survived re-import. Audio tags appeared only on the answer faces.

**Learner workflow.** Reviewing Spanish *perro* in reverse shows the gloss “dog”. Revealing the answer shows *perro* and its example sentence. The forward card still includes the full definition and examples.

**Implementation**

1. Mark the example and its line break as one element in the shared card formatter. Give the reverse question a dedicated wrapper and hide examples inside that wrapper.
2. Render the full definition separately on the reverse answer. Keep the existing model ID, field order, template order and note GUIDs to support re-imports.
3. Update the README limitation and preview both directions. Explain that a dictionary gloss can itself contain the headword.

**Acceptance.** Export reverse cards from the CLI and chat, inspect both faces with examples present and absent, and re-import into a disposable Anki profile. Verify existing note identity and both review directions.
