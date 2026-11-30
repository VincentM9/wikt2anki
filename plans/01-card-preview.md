# 1. Preview cards and choose meanings

Status — Implemented and covered by `tests/test_preview.py`

**Learner workflow.** After adding Spanish *banco*, run `/preview es: banco` to see its front, numbered meanings, examples and source. Run `/keep es: banco 2` to keep the bench meaning. Use `all` to restore the original selection.

**Implementation**

1. Keep the dictionary senses and the selected sense numbers together in each chat entry. Render the selected senses with the existing HTML formatter at export time.
2. Resolve a card by its spelling and optional language. Report ambiguous spellings, support phrases, and show the most recent card for a bare `/preview`.
3. Show which senses are included and allow one or more numbers. Keep the source and Anki note ID stable across edits. Repeated lookups must preserve a learner's explicit choice.

**Acceptance.** Build a two-sense card, keep its second meaning, and inspect the actual TSV and Anki note. Both must contain that meaning and its examples. Restoring all must bring back the first meaning without another lookup. Invalid selections and ambiguous words must leave the deck intact.
