"""How common words are, from the wordfreq package's lists (about 40 languages, offline).

wordfreq's data was collected up to 2021 and isn't updated any more. Checking single
Japanese or Chinese words needs extra word-splitting packages (MeCab, jieba); the lists
of most common words work without them.
"""


def _wordfreq(lang):
    """The wordfreq module, or a message saying why `lang` can't be used."""
    try:
        import wordfreq
    except ImportError:
        return None, "Word frequencies aren't available: the wordfreq package isn't installed."
    if lang not in wordfreq.available_languages():
        have = ", ".join(sorted(wordfreq.available_languages()))
        return None, f"No word-frequency list for '{lang}'. Languages with one: {have}."
    return wordfreq, None


def frequency_label(zipf):
    """Describe a Zipf frequency (about 7 for "the", 0 for unknown words) in words."""
    if zipf >= 6:
        return "extremely common"
    if zipf >= 5:
        return "very common"
    if zipf >= 4:
        return "common"
    if zipf >= 3:
        return "uncommon"
    return "rare" if zipf > 0 else "not in the frequency list"


def word_frequency(words, lang="en"):
    """One line per word: "perro: 4.9 (common)"."""
    wordfreq, problem = _wordfreq(lang)
    if problem:
        return problem
    lines = []
    for word in dict.fromkeys(w.strip() for w in words if w.strip()):
        try:
            zipf = wordfreq.zipf_frequency(word, lang)
        except Exception as e:  # e.g. Japanese and Chinese need extra word-splitting packages
            lines.append(f"{word}: unknown ({type(e).__name__}: {e})")
            continue
        lines.append(f"{word}: {zipf:.1f} ({frequency_label(zipf)})")
    return "\n".join(lines) or "No words given."


def common_word_list(lang="en", count=50, start=0, *, skip=None, max_count=200):
    """Return (words, last_rank, error_message) from the language's frequency list."""
    wordfreq, problem = _wordfreq(lang)
    if problem:
        return [], 0, problem
    count, start = max(1, min(count, max_count)), max(0, start)
    words = (w for w in wordfreq.iter_wordlist(lang) if not any(c.isdigit() for c in w))
    if skip:
        words = filter(lambda w: not skip(w), words)
    chosen = []
    rank = 0
    for rank, word in enumerate(words, 1):
        if rank > start:
            chosen.append(word)
            if len(chosen) == count:
                break
    return chosen, rank, None


def common_words(lang="en", count=50, start=0, *, skip=None):
    """The language's most common words, from rank start+1, at most 200 at a time."""
    start = max(0, start)
    chosen, rank, problem = common_word_list(lang, count, start, skip=skip, max_count=200)
    if problem:
        return problem
    if not chosen:
        return f"The '{lang}' list has only {rank} words."
    label = " by frequency (excluding known words)" if skip else " by frequency"
    return f"Words {start + 1}-{start + len(chosen)}{label}: " + ", ".join(chosen)
