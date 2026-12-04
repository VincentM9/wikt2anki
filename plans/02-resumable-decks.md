# 2. Resume an unfinished deck

Status — Implemented. `tests/test_drafts.py` exercises interruption, restore, concurrent edits and failed checkpoints.

**Learner workflow.** Close chat while building a deck. At the next interactive startup, choose **Resume last deck** or **Start new deck**. Provide `chat --resume` for a scripted session.

**Implementation**

1. Store a versioned local draft under the configured data directory. Include word, language, original senses, selections, examples, source, last lookup language, export state and legacy GUID language. Keep API keys and conversation history out of the draft.
2. Checkpoint at the operations that change the deck, including individual completed lookups in a batch, removals, sense edits and successful exports. Use atomic writes or SQLite transactions. Give concurrent sessions independent drafts so one cannot overwrite another.
3. Restore the draft before the first chat turn and include its deck summary in the model's initial context. Offer recovery for unreadable or unsupported drafts and keep their files available.

**Acceptance.** Interrupt a multiword lookup after the first addition, restart, and export the recovered card. Repeat with a multilingual deck, an edited meaning and the last word removed. Verify failed writes preserve the previous checkpoint and piped input gains no unexpected prompts.
