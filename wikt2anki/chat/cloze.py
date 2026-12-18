"""Choose an example and an exact text span for an Anki cloze."""

import re
from dataclasses import replace

from ..cards import Cloze
from . import tools


def select(options, prompt):
    for i, option in enumerate(options, 1):
        print(f"  {i}. {option}")
    answer = input(prompt).strip()
    for i in range(len(options)):
        if answer == str(i + 1):
            return i
    return None


def add_cloze(key):
    entry = tools.cards[key]
    examples = entry.examples()
    if not examples:
        print("This card has no examples to hide a word in.")
        return False
    try:
        chosen = select(examples, "Choose a sentence number, or Enter to cancel: ")
        if chosen is None:
            return False
        sentence = examples[chosen]
        target = input(f"Exact text to hide [default: {key[0]}]: ").strip() or key[0]
        spans = [Cloze(sentence, m.start(), m.start() + len(target))
                 for m in re.finditer(f"(?={re.escape(target)})", sentence)]
        if not spans:
            print(f"{target!r} does not occur in this sentence.")
            return False
        index = 0 if len(spans) == 1 else select([s.question() for s in spans], "Choose occurrence: ")
        if index is None:
            return False
    except (KeyboardInterrupt, EOFError):
        return False
    cloze = spans[index]
    print(f"Cloze: {cloze.question()}\nAnswer: {cloze.sentence}")
    if cloze in entry.clozes:
        print("This cloze is already in the deck.")
        return False
    tools.cards[key] = replace(entry, clozes=(*entry.clozes, cloze))
    tools.unsaved = True
    tools.checkpoint([key])
    return True
