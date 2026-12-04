# 6. Make fill-in-the-blank cards

Status — Implemented. `tests/test_study_features.py` checks exact occurrence selection, draft recovery, Anki markup and stable IDs across exports.

**Import check.** Anki's backend rendered the cloze and kept its card ID on a second import.

**Learner workflow.** Select an example for French *pomme*, choose the occurrence to hide, and preview “Je mange une […]”. Revealing the answer restores the sentence and its source.

**Implementation**

1. Number the examples in the card preview. Let the learner select a sentence and an exact occurrence, including inflected forms and multiword expressions. Store the original sentence and character span in the draft.
2. Produce a separate Anki cloze note with an identity derived from the vocabulary entry, sentence and span. Use a cloze model and escape the sentence before adding cloze markup. Preserve the original vocabulary note.
3. Show the completed sentence, meaning and attribution on reveal. Explain the export format required for a working cloze card.

**Acceptance.** Test repeated words, accented forms, punctuation and HTML characters. Inspect and import the package, confirm only the chosen occurrence is hidden and verify that a repeat export updates the same cloze note.
