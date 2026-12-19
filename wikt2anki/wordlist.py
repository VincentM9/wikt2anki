"""Word-list rules shared by the deck command and chat."""


def read_words(path):
    """One word or phrase per line, including files saved with a UTF-8 BOM."""
    with open(path, encoding="utf-8-sig") as stream:
        for line in stream:
            word = line.strip()
            if word and not word.startswith("#"):
                yield word


def unique_words(words):
    """Keep first occurrences in order. Case can distinguish dictionary entries."""
    return list(dict.fromkeys(word for word in map(str.strip, words) if word))
