# wikt2anki

Turn words into Anki flashcards with definitions from [Wiktionary](https://en.wiktionary.org).

Each card has the word on the front. The back has its definitions, grouped by part of speech, with a couple of example sentences and a link to the Wiktionary page.

You can use it three ways:

- **Deck:** give it a list of words and get a deck.
- **Chat:** tell an AI what you want ("30 common Spanish verbs") and it builds the deck.
- **Desktop app:** do either in a window instead of the terminal.

## Setup

You need Python 3.11 or newer. Download the project, then run:

```sh
python run.py
```

The first run sets everything up in a `.venv` folder. After that, every command runs through `run.py` and you never need to activate anything.

If something goes wrong:

- `python` not found on Linux or macOS: use `python3`.
- Setup fails on Debian, Ubuntu or Mint: run `sudo apt install python3-venv` first.
- Ubuntu 22.04 ships Python 3.10: install a newer Python (for example from the deadsnakes PPA) and use `python3.11 run.py`.

To update wikt2anki later, run `python run.py dictionary update app`, or type `/update app` in the chat.

## Make a deck from a list of words

```sh
python run.py deck hello world serendipity
```

This creates `wiktionary.apkg`. Double-click it, or use **File > Import** in Anki.

More examples:

```sh
python run.py deck -f words.txt                      # words from a file, one per line
python run.py deck chien maison --lang fr            # French words, English definitions
python run.py deck -f words.txt -o french.apkg --deck "French vocab"
python run.py deck -f words.txt --anki               # send straight to Anki (needs AnkiConnect)
```

In a word file, put one word or phrase per line. Blank lines and lines starting with `#` are skipped.

`--anki` needs the [AnkiConnect](https://ankiweb.net/shared/info/2055492159) add-on (code `2055492159`) and Anki open on the same computer.

### Options

| Option | What it does |
|---|---|
| `-f FILE` | Read words from a file |
| `-l`, `--lang` | Language of the words, such as `fr`, `es` or `ja` (default `en`). |
| `--defs` | Language of the definitions, such as `fr`, `de` or `es` (default `en`; non-English uses `--offline`) |
| `-d`, `--deck` | Deck name in Anki (default "Wiktionary Vocabulary") |
| `-o FILE` | Output file (default `wiktionary.apkg`) |
| `--tsv FILE` | Write a plain text file instead, for Anki's import screen |
| `--anki` | Send cards to a running Anki instead of writing a file |
| `-n` | Definitions per word (default 3) |
| `--no-examples` | Leave out example sentences |
| `--reverse` | Also make definition → word cards |
| `--offline` | Use your downloaded dictionary instead of the internet (see [Offline dictionary](#offline-dictionary)) |

Run `python run.py deck --help` for the rest.

## Chat with an AI

```sh
python run.py chat
```

Menus walk you through picking a provider and a model. Then just ask for what you want:

```
you> 4 French words for fruit, beginner level
  pomme: 3 definition(s)
  banane: 3 definition(s)
  ...
you> save it as fruit.apkg
```

You can paste a paragraph and ask for cards for the hard words, ask for words on a topic or level, or ask it to write your own question-and-answer cards. The AI can also check how common words are and search the web.

It can download public-domain books, PDFs, subtitles, video captions and audio clips into a temporary folder to read them. It asks before each download; `/downloads auto` stops asking for the rest of the session. Transcribing audio runs locally and downloads speech recognition (about 450 MB with the model) the first time, after you approve. Downloads are read inside the operating system's sandbox (bubblewrap on Linux, which you may need to install with `sudo apt install bubblewrap`; built in on macOS and Windows). If it isn't available, the app asks before using weaker protection.

### Which AI to use

| Provider | Cost | Get a key |
|---|---|---|
| OpenRouter | Free models available | [openrouter.ai/keys](https://openrouter.ai/keys), or log in from the menu |
| Claude | Paid | [console.anthropic.com](https://console.anthropic.com/) |
| OpenAI | Paid | [platform.openai.com](https://platform.openai.com/api-keys) |
| Gemini | Free tier, then paid | [aistudio.google.com](https://aistudio.google.com/apikey) |
| Local model | Free, runs on your computer | No key. Install [Ollama](https://ollama.com), [LM Studio](https://lmstudio.ai) or similar. |

Your key is checked and saved in a `.env` file in the project folder, so you only enter it once. That file never gets committed to git. Delete a line from it to forget that key.

Local models are found automatically when their server is running. Smaller models make more mistakes, so use `/list` to see what's really in the deck.

### Commands

Commands change the deck directly. They don't use the AI, so they're instant and free. You can use only commands, with no AI or key at all:

```sh
python run.py chat --commands-only
```

| Command | What it does |
|---|---|
| `/add es: hola, gracias` | Look up words and add them |
| `/card es: gracias \| thank you` | Add your own card |
| `/remove gracias` | Remove words |
| `/list` | Show the deck |
| `/preview es: banco` | Show a card |
| `/keep es: banco 2` | Keep only some meanings |
| `/undo`, `/redo` | Undo or redo the last change |
| `/save words.apkg` | Save the deck (`.apkg` or `.tsv`) |
| `/send My deck` | Send the deck to a running Anki |
| `/mine es: episode.srt` | Pick words from subtitles, books, text, audio, or URLs |
| `/cloze fr: pomme` | Make a fill-in-the-blank card |
| `/pronounce es: casa` | Add pronunciation and audio |
| `/known es: casa` | Remember words you already know |
| `/known sync es:` | Sync known words from your Anki collection |
| `/next es: 20` | Suggest the most frequent unknown words |
| `/downloads` | Show or set download approval (`ask` / `auto`) and list session files |
| `/help` | Show every command |

Your deck is saved as a draft while you work. Next time, the chat offers to pick up where you left off (or use `--resume`). Type `quit` to leave.

`/known sync es:` reads the words you've already reviewed in Anki (through AnkiConnect) into your known list, so the AI, `/mine` and `/next` skip them (`/add` still adds what you ask for). It finds wikt2anki cards by their `wikt2anki::es` tag. Cards made with an older version don't have the tag yet: send the deck to Anki again (`--anki` or `/send`) to add it, or name the deck and field, like `/known sync es: deck "Spanish" field Word`. Add `mature` to count only cards with an interval of 21 days or more, or `reviewed` to go back to counting every reviewed card. Settings are remembered, and the chat refreshes them quietly at startup when Anki is open.

### Sentence mining

`/mine LANG: SOURCE` extracts new words in any language from subtitles (`.srt`, `.vtt`, `.ass`, `.ssa`), plain text (`.txt`), books and documents (`.epub`, `.pdf`, `.html`/`.htm`), local or downloaded audio (transcribed locally with short clipped audio added to each card when PyAV is available), and public URLs including video pages (captions only). Words are ranked by how often they appear in the source, then by general frequency, skipping known words and words already in the deck. Each card keeps its sentence with the mined word highlighted, its label, timestamp when available, and a clickable link (timestamped for YouTube). Books, PDFs, HTML, audio transcription, and clip cutting run inside the OS sandbox.

### Useful chat options

| Option | What it does |
|---|---|
| `--provider`, `--model` | Pick the AI without the menus |
| `--offline` | Look words up in your downloaded dictionary |
| `--defs` | Language of the definitions, such as `fr`, `de` or `es` (default `en`; non-English uses `--offline`) |
| `--no-web` | Don't let the AI use the web |
| `--no-log` | Don't keep a chat log |
| `--resume` | Reopen your last draft |

Chat logs are kept in `data/chat-logs/`, so you can attach one when reporting a problem (type `/log` to see where it is). They can contain what you typed, so read it first.

## Desktop app

```sh
python run.py gui
```

This opens the same features in a window: a deck list, a card preview and a chat box. Set up a dictionary or an AI under **Edit > Preferences**. The commands above work here too, without a key.

The first launch downloads the extra packages it needs (on Linux about 100–200 MB). If a window can't open, for example over SSH, it opens in your web browser instead. You can choose that yourself with `--browser`.

## Anki add-on

You can also make cards straight inside Anki without opening a terminal or installing AnkiConnect:

```sh
python run.py addon
```

This creates `dist/wikt2anki.ankiaddon`. In Anki, open **Tools > Add-ons > Install from file…**, pick that file, and restart Anki. Then open **Tools > Wiktionary cards…** to enter a language, words, deck name, and options.

## Offline dictionary

You can download Wiktionary for a language and look words up without internet:

```sh
python run.py dictionary download es fr       # or /download es in the chat
python run.py deck pomme maison --lang fr --offline
```

To get definitions in another language (such as French, German, Spanish, Portuguese, Russian, Chinese, Japanese, Polish, Dutch, Italian, Korean, Greek, Vietnamese, Czech or Turkish), add `--defs`:

```sh
python run.py dictionary download en --defs fr   # or /download en --defs fr in the chat
python run.py deck bird --lang en --offline --defs fr
python run.py chat --offline --defs fr
```

Spanish is about 100 MB, English about 530 MB (non-English editions are smaller, e.g. English words in French Wiktionary are about 23 MB). Check for newer data with `python run.py dictionary languages` and update with `python run.py dictionary update`. Existing English-definition databases keep working without re-downloading.

The data comes from [kaikki.org](https://kaikki.org/) and is stored in `data/`. To keep it somewhere else, set `WIKT2ANKI_DATA` to a folder. The chat AI still needs internet unless you use a local model.

## Good to know

- **Re-importing is safe.** Making the same deck again and importing it updates your cards instead of duplicating them. If you first imported a deck in a language other than English with an older version, add `--legacy-guid-lang fr` (your language) every time so Anki keeps your review history.
- **Don't mix methods for one deck.** Sending a deck with `--anki` and also importing it as a `.apkg` can create duplicates. Stick to one, and use either `--reverse` or no `--reverse` every time.
- **Online lookups use English Wiktionary.** Online definitions are always in English. For definitions in another language, download that edition for the offline dictionary with `--defs` (see [Offline dictionary](#offline-dictionary)).
- **Words that weren't found** are listed at the end so you can fix the spelling and try again.
- **Lookups are rate-limited** to respect Wikimedia's rules. If you see "too many requests", add `--delay 1`.

## Project layout

```
run.py              sets up .venv and runs the commands
requirements.txt
requirements-gui.txt
tests/              python run.py -m unittest discover tests
addon/              Anki add-on (built with python run.py addon)
wikt2anki/
  deck.py           the deck command
  cards.py          writes .apkg and .tsv files
  anki_connect.py   sends cards to Anki
  chat/             the chat command
  dictionary/       online and offline lookups
  gui/              the desktop app
  web/              web search for the AI
```

## Credits

Definitions and examples come from [Wiktionary](https://www.wiktionary.org/) under [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/). If you share a deck, keep that credit; each card links back to its page.

Word frequencies come from [wordfreq](https://github.com/rspeer/wordfreq) by Robyn Speer. The web search code in `wikt2anki/web/` is adapted from [Agent Reach](https://github.com/Panniantong/Agent-Reach) (MIT License; see `wikt2anki/web/LICENSE-agent-reach`).
