# 4. Mine vocabulary from subtitles

Status — Implemented for Spanish and English. `tests/test_study_features.py` checks selection, cancellation and exported context.

**Learner workflow.** Run `/mine es: episode.srt`, inspect a numbered list of words with their subtitle lines, and choose which to add. Each accepted card carries the sentence and timestamp where the learner encountered it.

**Implementation**

1. Parse local UTF-8 SubRip files, including BOMs, multiline cues and CRLF endings. Keep cue times and collect useful text after removing subtitle formatting. Summarize malformed cues.
2. Start with Spanish tokenization. Deduplicate candidates, count occurrences, keep a representative cue and page the list. Explain how to select or cancel before any lookups.
3. Look up the selection through the existing dictionary path. Keep the original subtitle text separate from dictionary examples and attach the filename and timestamp to the card and draft.

**Acceptance.** Mine a small fixture with repeated words, accents and malformed cues. Cancel once, then select two words. Check that only the selections enter the deck and that Unicode, source context and time survive resuming and exporting.
