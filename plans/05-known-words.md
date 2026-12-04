# 5. Remember vocabulary the learner already knows

Status — Implemented. `tests/test_study_features.py` covers the language boundary, duplicate markings, explicit additions and removal from the known list.

**Learner workflow.** Use `/known es: casa, perro` once. Future subtitle sessions skip these candidates and report how many were skipped. Allow listing known words and undoing a mistaken addition.

**Implementation**

1. Store known vocabulary independently of any deck or draft in the configured data directory. Key it by language and normalized spelling. Normalize Unicode and case while preserving accents and the display spelling.
2. Add commands for marking, listing and unmarking words. Make repeated additions harmless and keep explicit manual deck additions available.
3. Apply the filter before subtitle pagination and to vocabulary suggestions in chat. Include the skipped count in feedback. A word marked known stays in existing decks unless the learner removes it there.

**Acceptance.** Mark Spanish *pan*, restart, and mine Spanish and English subtitles containing that spelling. Only Spanish candidates should be filtered. Unmark it and verify that it reappears.
