# 7. Add IPA and offline pronunciation audio

Status — Implemented for Spanish. A live `casa` lookup returned IPA and recording metadata. Wikimedia returned HTTP 429 for the audio download. Package tests cover cached recordings, attribution, offline export and IPA fallback. Listening on a device remains a manual check.

**Learner workflow.** Opt in to pronunciation for Spanish. Preview a regional IPA transcription and listen to the recording after importing the deck, including with the device offline.

**Import check.** Anki's backend imported a test WAV into a disposable collection. The media bytes matched the original, and the answer faces referenced that local file after re-import.

**Implementation**

1. Start with Spanish entries that have identifiable pronunciation data. Trace a real entry from its IPA and regional label to an audio file and its attribution. Keep pronunciation records separate from definitions.
2. Resolve a matching recording and cache it in the data directory. Store the file source, creator and license alongside it. Reuse cached files and allow IPA-only cards when a recording is missing.
3. Include selected media in the Anki package using stable collision-resistant filenames. Add the sound reference and attribution to the answer and preserve existing vocabulary note IDs.

**Acceptance.** Test an IPA-only entry, a word with two regional variants, a missing download and two notes sharing a recording. Inspect the package media map, import it into Anki, and play the recording offline.

**Reference entry.** The Spanish Wiktionary extract lists a transcription and recording together for *casa*. The Commons image information endpoint supplies the original file, creator and license. [Kaikki entry](https://kaikki.org/eswiktionary/All%20languages%20combined/meaning/c/ca/casa.html) · [Commons metadata API](https://www.mediawiki.org/wiki/API:Imageinfo)
