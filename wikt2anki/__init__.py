"""wikt2anki: make Anki flashcards from Wiktionary definitions.

    chat/          the AI chat: menus, providers, the tools the AI can call
    dictionary/    where definitions and word data come from: online Wiktionary, the
                   offline database, kaikki.org downloads and word frequencies
    web/           web search and page reading for the AI (adapted from Agent Reach)
    deck.py        the `deck` command: look up a word list and write a deck
    cards.py       writing Anki decks (.apkg) and import files (.tsv)
    app_update.py  updating wikt2anki itself from GitHub
    paths.py       where the data and keys are kept

Run it with `python run.py <command>` (or `python -m wikt2anki <command>`).
"""
