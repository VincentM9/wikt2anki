# wikt2anki

Turn a list of words into Anki flashcards with definitions pulled from [Wiktionary](https://en.wiktionary.org).

Each card has the word on the front. On the back are its definitions, grouped by part of speech, with up to two usage examples for each definition. Each card also stores a link to the Wiktionary page it came from.

## Setup

Use Python 3.10 or newer for the full installation, including chat mode.

The easiest way is `run.py`, which works on Linux, macOS and Windows. The first time you use it, it creates a virtual environment in `.venv` and installs everything. After that it runs whatever you ask with that environment, so you never have to activate it:

```sh
python run.py chat.py --provider local
python run.py make_deck.py hello world serendipity
python run.py -m unittest discover tests
```

On Linux and macOS, use `python3` if `python` isn't found. If `requirements.txt` changes, `run.py` reinstalls the packages automatically. If creating the environment fails on Debian, Ubuntu or Mint, run `sudo apt install python3-venv` first.

To update wikt2anki itself, type `/update app` in the chat or run `python offline.py update app`. If you cloned it with git, this downloads the latest version from GitHub. It never overwrites files you've edited: it stops and tells you instead. Restart the app afterwards.

Or install by hand:

```sh
pip install -r requirements.txt
```

`genanki` is only needed to write `.apkg` files, and `anthropic`, `openai`, `questionary` and `rich` are only needed for [chat mode](#chat-mode-let-an-ai-pick-the-words). If you only use `--tsv`, `requests` is enough.

## Quick start

```sh
python make_deck.py hello world serendipity
```

This writes `wiktionary.apkg`. To use it, double-click the file or use **File > Import** in Anki. The cards go into a deck called "Wiktionary Vocabulary".

The bundled `top_1000_english.apkg` sample contains 716 notes, despite its filename.

## Usage

```sh
# Words on the command line, custom output file
python make_deck.py hello world serendipity -o words.apkg

# Words from a file, French entries, custom deck name
python make_deck.py -f words.txt --lang fr --deck "French vocab"

# Plain-text import file instead of a .apkg
python make_deck.py -f words.txt --tsv words.tsv
```

### Word lists

Put one word or phrase per line. Blank lines and lines that start with `#` are skipped, and duplicates are removed, keeping the first occurrence.

```text
# chapter 3
serendipity
ephemeral
red herring
```

You can give words on the command line and `--file` together.

### Options

| Option | Default | Description |
|---|---|---|
| `-f`, `--file` | | Text file with one word per line |
| `-l`, `--lang` | `en` | Language of the words, as a code such as `en`, `fr`, `de`, `es` or `ja` (see below) |
| `-d`, `--deck` | `Wiktionary Vocabulary` | Name of the Anki deck |
| `-o`, `--out` | `wiktionary.apkg` | Path of the `.apkg` file to write |
| `--tsv` | | Write a tab-separated file for Anki's **File > Import** instead of a `.apkg` |
| `-n`, `--max-defs` | `3` | Maximum number of definitions per word |
| `--no-examples` | off | Leave out usage examples |
| `--reverse` | off | Also make definition → word cards (`.apkg` only) |
| `--legacy-guid-lang` | `en` | Language that uses the older note IDs when updating an existing `.apkg` deck (also available in chat mode) |
| `--delay` | `0.5` | Seconds to wait between requests |
| `--wiki` | `en` | Which Wiktionary to query. Only `en` works at present (see [Limitations](#limitations)) |
| `--offline [DB]` | off | Look words up in a local database instead of online (see [Offline mode](#offline-mode)). `DB` defaults to `wiktionary.db` |

### Learning other languages

`--lang` chooses which language's entry to read from the Wiktionary page. The definitions are always in English. For example, `--lang fr` looks up French words and gives English definitions:

```sh
python make_deck.py chat chien maison --lang fr --deck "French vocab"
```

This matters for words that exist in more than one language. Without `--lang fr`, `chat` would get the English entry ("to be engaged in informal conversation") instead of "cat".

## Chat mode: let an AI pick the words

`chat.py` lets you describe what you want in plain language. The AI chooses suitable words, looks them up with the same Wiktionary code, and saves the deck when you ask it to. It works with Claude, OpenAI, Gemini or OpenRouter. You need an API key for one of them. OpenRouter's keys are free and give you access to free models (see [Free models with OpenRouter](#free-models-with-openrouter)):

| Provider | Environment variable | Get a key | Default model |
|---|---|---|---|
| Claude | `ANTHROPIC_API_KEY` | [console.anthropic.com](https://console.anthropic.com/) | `claude-opus-5-5` |
| OpenAI | `OPENAI_API_KEY` | [platform.openai.com](https://platform.openai.com/api-keys) | `gpt-5` |
| Gemini | `GEMINI_API_KEY` | [aistudio.google.com](https://aistudio.google.com/apikey) | `gemini-3.5-flash` |
| OpenRouter | `OPENROUTER_API_KEY` | [openrouter.ai/keys](https://openrouter.ai/keys) (free) | `openrouter/free` |

Start the chat:

```sh
python run.py chat.py      # or: python chat.py
```

In a terminal, you choose everything with arrow-key menus. Use ↑/↓ and Enter to choose, and ← to go back to the previous menu:

1. **Mode:** look words up online on Wiktionary, or offline in your `wiktionary.db` (see [offline mode](#offline-mode)). Offline is greyed out until the database exists.
2. **Provider:** Claude, OpenAI, Gemini or a local model. The menu shows which providers already have a key set in the environment.
3. **Model:** only for local models. You pick from the models your server has installed.

Then paste your API key if one is needed. It stays hidden while you paste it. The chat opens with the Anki logo and a summary of your choices.

Options given on the command line skip their menu: `--offline` skips the mode menu, `--provider` the provider menu and `--model` the model menu. `--no-menu` turns the menus off and uses plain prompts, which also happens automatically when the input isn't a terminal (for example when it's piped). Without a provider menu, the script works out the provider from how the key starts:

- `sk-ant-` is Claude.
- `sk-or-` is OpenRouter.
- Any other `sk-` is OpenAI.
- `AIza` or `AQ.` is Gemini.

If it can't tell, it asks you. Before the chat starts, it checks that the key works, and asks again if it doesn't.

Once a key works, it's saved in a `.env` file in the project folder, so you're only asked once. The file looks like this, and you can also edit it yourself:

```sh
OPENROUTER_API_KEY=sk-or-v1-...
GEMINI_API_KEY=AIza...
```

`.env` is listed in `.gitignore` so it never gets committed, and on Linux and macOS only your user account can read it. If a saved key stops working, the script tells you, asks for a new one and replaces the old one. To forget a key, delete its line.

Environment variables from the table above also work, and they take priority over `.env`:

```powershell
$env:GEMINI_API_KEY = "your-key"     # macOS/Linux: export GEMINI_API_KEY=your-key
```

If more than one key is set and you don't use the menus, the script uses Claude, then OpenAI, then Gemini, then OpenRouter. You can also choose the provider and model yourself:

```powershell
python chat.py --provider gemini
python chat.py --provider openai --model gpt-5-mini
```

### Free models with OpenRouter

[OpenRouter](https://openrouter.ai) gives one API key access to models from many companies, including a changing set of free ones. Choose **OpenRouter** in the provider menu. If you don't have a key saved yet, you can either:

- **Log in with your browser:** the script opens OpenRouter, you log in (or sign up) and approve wikt2anki, and a key is created on your account and saved to `.env`. This uses OpenRouter's official [OAuth PKCE](https://openrouter.ai/docs/guides/overview/auth/oauth) login. When no browser can be opened, for example over SSH, you get a link to open on any device and paste back the code it shows.
- **Paste an API key** that you made at [openrouter.ai/keys](https://openrouter.ai/keys).

Without the menus:

```sh
python chat.py --login                                                   # browser login
python chat.py --provider openrouter                                     # openrouter/free
python chat.py --provider openrouter --model google/gemma-4-31b-it:free  # a specific free model
```

- **Model menu:** lists the free models that can use tools, which chat mode needs. The list is read from OpenRouter each time, so it's always current.
- **`openrouter/free`** (the default) sends each request to one of the free models. It always works, but the model can change from one reply to the next. Picking one specific model gives more consistent results.
- **Limits:** free models have a per-minute and a daily request limit, and the limits are higher if you've ever bought credits. The welcome screen shows how many free requests you have left today. Popular free models are also often busy, so if you get rate-limited, wait a little or pick another model.
- **Privacy:** some free models are only available if you allow providers to log or train on your prompts. If you get an error about your data policy, check [openrouter.ai/settings/privacy](https://openrouter.ai/settings/privacy).

Paid OpenRouter models work too. Use `--model` with any model ID from [openrouter.ai/models](https://openrouter.ai/models).

### Local models (no API key)

You can also run a model on your own computer through any OpenAI-compatible server, such as [Ollama](https://ollama.com), llama.cpp, LM Studio or Foundry Local. Nothing is sent to an AI company and there's no usage cost:

```sh
ollama pull gemma4:e4b
python chat.py --provider local --model gemma4:e4b
python chat.py --provider local --model gemma4:e4b --offline     # no internet needed at all
python chat.py --provider local --base-url http://localhost:8080/v1 --model my-model   # other servers
```

`--base-url` defaults to Ollama's address, `http://localhost:11434/v1`. If the server doesn't list the model you asked for, the script warns you and shows which models it has. Small models are less reliable at choosing and calling the lookup tools than the cloud providers.

Here is a real session with Gemini:

```
you> 4 French words for fruit, beginner level
  pomme: 3 definition(s)
  banane: 3 definition(s)
  orange: 3 definition(s)
  fraise: 3 definition(s)

ai> I've added 4 beginner-level French words for fruit to your deck: ...

you> remove one of them, then save as fruit.apkg with deck name "Fruit test"
  saved 3 card(s) to C:\Users\you\fruit.apkg

ai> I've removed fraise and saved the remaining 3 words (pomme, banane, orange) ...
```

Other things you can ask for:

- **Words from a text:** paste a paragraph and ask for cards for the hard words in it.
- **A topic or level:** for example, "30 GRE words about arguing".
- **Changes to the list:** ask the AI to list what's in the deck so far, or to remove words.

The AI can only save `.apkg` or `.tsv` files, and only in the folder you ran the script from. Each message sent to the AI costs a small amount of API usage (or one of your free daily requests on OpenRouter). To leave, type `quit`. If you quit with unsaved changes, the script tells you.

### Commands

You can also change the deck yourself with commands. They don't use the AI, so they're instant, free, and keep working if your key stops working. Type `/help` to see them:

| Command | What it does |
|---|---|
| `/add es: hola, gracias, buenos días` | Look up words and add them. The prefix (`es:`, `fr:`, ...) picks the language; without one, `/add` uses the language of the last lookup. |
| `/add words.txt` | Add every word in a text file, one per line, like `make_deck.py -f`. This is the way to add hundreds of words: asking the AI for that many in one message works badly. |
| `/remove gracias` | Remove words (`/remove es: hola` if the word is in the deck in more than one language). |
| `/list` | Show the words in the deck. |
| `/save words.apkg` | Save the deck as an Anki package, or as `.tsv`. |
| `/languages`, `/download es`, `/update` | Manage the languages for offline lookups (see [Offline mode](#offline-mode)). |
| `/update app` | Update wikt2anki from GitHub. |

Separate words with commas. Spaces work too when there are no phrases (`/add perro gato`). The AI is told about changes you make with commands the next time you send it a message.

## Offline mode

You can look words up without internet access, using a copy of Wiktionary from [kaikki.org](https://kaikki.org/). Kaikki publishes Wiktionary already converted to JSON.

Each language comes from English Wiktionary, so the definitions are always in English. For example, Spanish gives you the Spanish words with their English definitions.

**1. Download the languages you want.** In the chat, or from the command line:

```sh
/download es                          # in the chat; also /download Spanish, /download Galician
python offline.py download es fr      # from the command line
```

This downloads the language's file from kaikki.org with a progress bar and adds it to `wiktionary.db`. Spanish is about 100 MB and takes under a minute; English is about 530 MB. The downloaded file is deleted afterwards, because the database holds the data. Downloading a language you already have does nothing, so you can't fetch the same data twice by accident.

**2. Check for updates now and then.** kaikki.org refreshes its data regularly. The `dumps` table in the database remembers the date of the data you installed, so the app can compare it with kaikki.org's without downloading anything:

```sh
/languages                            # table of your languages: ✓ up to date or ↑ update available
/update                               # update every language that has newer data
/update es fr                         # update only these
```

The same commands work as `python offline.py languages` and `python offline.py update`. If an update fails or you cancel it with Ctrl+C, the language keeps its old data.

Languages you built before dates were recorded show "date unknown" until you update them. If their kaikki file is still in the folder and matches the current one on kaikki.org, the date is filled in automatically.

<details>
<summary>Building from a file yourself</summary>

You can also download a file from kaikki.org yourself and build it, for example the all-language extract `raw-wiktextract-data.jsonl.gz` (about 3 GB) from the [raw data page](https://kaikki.org/dictionary/rawdata.html):

```sh
python offline.py build raw-wiktextract-data.jsonl.gz --lang fr --lang en
```

A filtered rebuild replaces the requested languages only. If any requested language has no usable entries or the input can't be read completely, the rebuild fails and the previous entries are kept. Without `--lang`, the file replaces the entire database. Languages built this way have no recorded date.

</details>

**3. Use `--offline`:**

```sh
python offline.py lookup pomme --lang fr                          # quick check
python make_deck.py chat pomme maison --lang fr --offline
python chat.py --offline                                          # the AI still needs internet,
python chat.py --offline --provider local                         # unless you use a local model
```

If a language isn't in your database, its words are looked up on online Wiktionary instead, and the chat says so. The mode menu shows which languages your database has.

Offline cards are a little different from online ones:

- **Examples:** foreign-language examples include their English translation, for example "manger une pomme — eat an apple".
- **Capitalisation:** if a word isn't found as typed, the lookup tries other capitalisations, so `haus` finds `Haus`.
- **Up to date:** the data is only as current as your download. `/languages` shows how old it is and whether kaikki.org has newer data.

`wiktionary.db` and the downloaded file are large, so keep them out of git.

## Output

The script prints a progress line for each word:

```
[1/3] hello: 3 definition(s)
[2/3] asdfgh: no 'en' entry found
[3/3] world: 3 definition(s)
Wrote 2 cards to wiktionary.apkg (deck 'Wiktionary Vocabulary')
Not found: asdfgh
```

The "Not found" list at the end includes words that have no entry in the chosen language and words whose request failed. You can fix the spelling of those words and run them again.

### Re-importing

Note IDs distinguish the deck, word and language. With the same deck name and options, you can regenerate and re-import a package without duplicating notes. English keeps the older word-only IDs by default. **If you previously imported a non-English deck**, pass `--legacy-guid-lang fr` (or its original language) on every export for that deck, including in chat mode. This lets Anki match your old notes and preserve their review history. Older IDs did not distinguish different languages for the same spelling; only one language can inherit those IDs in a given deck.

Running with and without `--reverse` uses two different note types. Pick one setting for each deck and keep using it.

### `.apkg` or `--tsv`

- **`.apkg`** (the default) includes the note type, its styling and the deck. Importing it is a single step.
- **`--tsv`** writes plain text with three columns: Word, Definition (as HTML) and Source. Use it if you want to map the columns onto your own note type when you import. Anki 2.1.54 and later read the header lines in the file and set the separator and HTML options for you.

For same-spelling words in multiple languages, use `.apkg` for repeat imports. TSV has no note IDs: select **Duplicate** for existing notes when importing a new multilingual TSV to keep both entries.

## Limitations

- **Definitions come only from English Wiktionary.** The script uses Wiktionary's REST definition API, which exists only on en.wiktionary.org. Other wikis respond with HTTP 501, so `--wiki fr` and similar values make every word fail.
- **Reverse cards can give away the answer.** Usage examples usually contain the word itself. If you use `--reverse`, consider adding `--no-examples` as well.
- **Rate limits.** The script waits `--delay` seconds between requests. If Wiktionary still responds with "too many requests" (HTTP 429), the script waits for the time the server asks for, up to 60 seconds, and retries once. If you see repeated errors, increase `--delay`.
- **Only the first definitions are used.** The script takes the first `--max-defs` definitions in page order, which can include entries such as "plural of …". To get more definitions, raise `-n`.

## Acknowledgements

All definitions and examples come from [Wiktionary](https://www.wiktionary.org/) under [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/). Each card's Source field links back to its page. If you share a deck made with this script, keep that attribution.
