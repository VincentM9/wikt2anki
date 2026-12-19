# wikt2anki

Turn a list of words into Anki flashcards with definitions pulled from [Wiktionary](https://en.wiktionary.org).

Each card has the word on the front. On the back are its definitions, grouped by part of speech, with up to two usage examples for each definition. Each card also stores a link to the Wiktionary page it came from.

## Setup

Use Python 3.11 or newer for the full installation, including chat mode. Ubuntu 22.04 ships Python 3.10, so install a newer one first (for example from the deadsnakes PPA) and run `python3.11 run.py ...`.

The easiest way is `run.py`, which works on Linux, macOS and Windows. The first time you use it, it creates a virtual environment in `.venv` and installs everything. After that it runs whatever you ask with that environment, so you never have to activate it:

```sh
python run.py chat                          # chat with an AI that builds the deck
python run.py chat --commands-only          # edit cards without an AI or API key
python run.py deck hello world serendipity  # make a deck from a word list
python run.py dictionary download es        # download a language for offline lookups
python run.py -m unittest discover tests    # run the tests
```

The commands used to be separate scripts (`chat.py`, `make_deck.py` and `offline.py`), and those names still work: `python run.py chat.py` is the same as `python run.py chat`. You can also run the commands without `run.py`, as `python -m wikt2anki chat`, if the requirements are installed.

On Linux and macOS, use `python3` if `python` isn't found. If `requirements.txt` changes, `run.py` reinstalls the packages automatically. If creating the environment fails on Debian, Ubuntu or Mint, run `sudo apt install python3-venv` first.

To update wikt2anki itself, type `/update app` in the chat or run `python run.py dictionary update app`. If you cloned it with git, this downloads the latest version from GitHub. It never overwrites files you've edited: it stops and tells you instead. Restart the app afterwards.

Or install by hand:

```sh
pip install -r requirements.txt
```

`genanki` is only needed to write `.apkg` files, and `anthropic`, `openai`, `questionary`, `rich` and `wordfreq` are only needed for [chat mode](#chat-mode-let-an-ai-pick-the-words). If you only use `deck --tsv`, `requests` is enough.

## Quick start

```sh
python run.py deck hello world serendipity
```

This writes `wiktionary.apkg`. To use it, double-click the file or use **File > Import** in Anki. The cards go into a deck called "Wiktionary Vocabulary".

### Edit a deck without an API key

Run `python run.py chat --commands-only` to open the deck editor without signing in or starting a model server. Try these commands at the `you>` prompt:

```text
/card es: buenos días | good morning
/preview
/undo
/redo
/save greetings.apkg
quit
```

Use `python run.py chat --commands-only --resume` to reopen the latest draft, including one started with an AI. You can also [look up words, choose meanings and make cloze cards](#commands). Dictionary lookups use Wiktionary unless you pass `--offline` and have the requested language installed.

## Usage

```sh
# Words on the command line, custom output file
python run.py deck hello world serendipity -o words.apkg

# Words from a file, French entries, custom deck name
python run.py deck -f words.txt --lang fr --deck "French vocab"

# Plain-text import file instead of a .apkg
python run.py deck -f words.txt --tsv words.tsv

# Send straight into a running Anki desktop (requires AnkiConnect add-on 2055492159)
python run.py deck hello world serendipity --anki --deck "My vocab"
```

### Word lists

Put one word or phrase per line in a UTF-8 file. A byte-order mark is fine. The app trims surrounding whitespace, skips blank lines and comments starting with `#`, and keeps the first occurrence of each spelling. Case matters.

```text
# chapter 3
serendipity
ephemeral
red herring
```

You can give words on the command line and `--file` together. Choose one of `--out`, `--tsv` or `--anki`, and use a different path from your word list and offline database.

### Options

| Option | Default | Description |
|---|---|---|
| `-f`, `--file` | | Text file with one word per line |
| `-l`, `--lang` | `en` | Language of the words, as a code such as `en`, `fr`, `de`, `es` or `ja` (see below) |
| `-d`, `--deck` | `Wiktionary Vocabulary` | Name of the Anki deck |
| `-o`, `--out` | `wiktionary.apkg` | Path of the `.apkg` file to write |
| `--tsv` | | Write a tab-separated file for Anki's **File > Import** instead of a `.apkg` |
| `--anki` | off | Send cards directly to a running Anki desktop via AnkiConnect (code `2055492159`) instead of writing a file |
| `-n`, `--max-defs` | `3` | Maximum number of definitions per word |
| `--no-examples` | off | Leave out usage examples |
| `--no-follow-forms` | off | Don't follow inflected-form definitions (such as "simple past of go") to their dictionary form |
| `--reverse` | off | Also make definition → word cards (`.apkg` only) |
| `--legacy-guid-lang` | `en` | Language that uses the older note IDs when updating an existing `.apkg` deck (also available in chat mode) |
| `--delay` | `0.25` | Minimum seconds between request starts across all workers |
| `--workers` | `3` | Concurrent online lookups (`1` to `3`) |
| `--wiki` | `en` | Which Wiktionary to query. Only `en` works at present (see [Limitations](#limitations)) |
| `--offline [DB]` | off | Look words up in a local database instead of online (see [Offline mode](#offline-mode)). `DB` defaults to `data/wiktionary.db` |

### Learning other languages

`--lang` chooses which language's entry to read from the Wiktionary page. The definitions are always in English. For example, `--lang fr` looks up French words and gives English definitions:

```sh
python run.py deck chat chien maison --lang fr --deck "French vocab"
```

This matters for words that exist in more than one language. Without `--lang fr`, `chat` would get the English entry ("to be engaged in informal conversation") instead of "cat".

## Chat mode: let an AI pick the words

The `chat` command lets you describe what you want in plain language. The AI chooses suitable words, looks them up with the same Wiktionary code, and saves the deck when you ask it to. It works with Claude, OpenAI, Gemini or OpenRouter, which need an API key, or with a [local model](#local-models-no-api-key), which doesn't. OpenRouter's keys are free and give you access to free models (see [Free models with OpenRouter](#free-models-with-openrouter)):

| Provider | Environment variable | Get a key | Default model |
|---|---|---|---|
| Claude | `ANTHROPIC_API_KEY` | [console.anthropic.com](https://console.anthropic.com/) | `claude-opus-5-5` |
| OpenAI | `OPENAI_API_KEY` | [platform.openai.com](https://platform.openai.com/api-keys) | `gpt-5` |
| Gemini | `GEMINI_API_KEY` | [aistudio.google.com](https://aistudio.google.com/apikey) | `gemini-3.5-flash` |
| OpenRouter | `OPENROUTER_API_KEY` | [openrouter.ai/keys](https://openrouter.ai/keys) (free) | `openrouter/free` |

Start the chat:

```sh
python run.py chat
```

In a terminal, you choose everything with arrow-key menus. Use ↑/↓ and Enter to choose, and ← to go back to the previous menu:

1. **Mode:** look words up online on Wiktionary, or offline in your `data/wiktionary.db` (see [offline mode](#offline-mode)). Offline is greyed out until the database exists.
2. **Provider:** Claude, OpenAI, Gemini, OpenRouter or **Local models**. The menu shows which providers already have a key set in the environment.
3. **Sign in** with a saved key, paste one at the hidden prompt, or use browser login for OpenRouter.
4. **Choose a model** from the provider’s catalog for that key. OpenRouter marks free and paid options. Local models are grouped by server.

For Gemini, selecting a model sends one short test request with tools enabled. It uses project quota and may incur a charge on a paid project. If Google denies access or reports zero quota for that model, the menu removes it and lets you pick again. A temporary rate limit leaves the model available to retry. Google applies quotas per project and model. [Gemini rate limits](https://ai.google.dev/gemini-api/docs/rate-limits)

The welcome screen shows the provider and model you selected. With menus off, chat uses the default in the table unless you pass `--model`. An explicit model ID skips the model menu and the Gemini test request.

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
python run.py chat --provider gemini
python run.py chat --provider openai --model gpt-5-mini
```

### Free models with OpenRouter

[OpenRouter](https://openrouter.ai) gives one API key access to models from many companies, including a changing set of free ones. Choose **OpenRouter** in the provider menu. If you don't have a key saved yet, you can either:

- **Log in with your browser:** the script opens OpenRouter, you log in (or sign up) and approve wikt2anki, and a key is created on your account and saved to `.env`. This uses OpenRouter's official [OAuth PKCE](https://openrouter.ai/docs/guides/overview/auth/oauth) login. When no browser can be opened, for example over SSH, you get a link to open on any device and paste back the code it shows.
- **Paste an API key** that you made at [openrouter.ai/keys](https://openrouter.ai/keys).

Without the menus:

```sh
python run.py chat --no-menu --login                      # browser login
python run.py chat --no-menu --provider openrouter        # openrouter/free
python run.py chat --no-menu --provider openrouter --model google/gemma-4-31b-it:free
```

- **Model menu:** shows tool-capable models from your account’s filtered catalog. Free-tier keys see free models. Paid keys with spending capacity can also choose paid models.
- **`openrouter/free`** (the default) sends each request to one of the free models. The model can change from one reply to the next. Picking one specific model gives more consistent results.
- **Limits:** free models have a per-minute and a daily request limit, and the limits are higher if you've ever bought credits. The welcome screen shows how many free requests you have left today. Popular free models are also often busy, so if you get rate-limited, wait a little or pick another model.
- **Privacy:** some free models are only available if you allow providers to log or train on your prompts. If you get an error about your data policy, check [openrouter.ai/settings/privacy](https://openrouter.ai/settings/privacy).

Paid OpenRouter models work too. Use `--model` with any model ID from [openrouter.ai/models](https://openrouter.ai/models).

### Local models (no API key)

You can also run a model on your own computer. Nothing is sent to an AI company and there's no usage cost. Choose **Local models** in the provider menu, and the model menu lists every model on every local server it finds, one section per server:

```
› Model (↑/↓ move · Enter choose · ← back)
   ── Ollama  localhost:11434
 » gemma4:e4b
   qwen3.6:latest
   ── LM Studio  localhost:1234
   google/gemma-4-e4b  (loaded)
   qwen/qwen3.5-9b
   ── llama.cpp  localhost:8080
   - server not running (run: llama-server -m MODEL.gguf)
```

It looks for these servers on their usual addresses:

| Server | Address | If it's installed but not running |
|---|---|---|
| [Ollama](https://ollama.com) | `localhost:11434` | run `ollama serve` |
| [LM Studio](https://lmstudio.ai) | `localhost:1234` | open LM Studio and start its server in the **Developer** tab (it's off by default) |
| [llama.cpp](https://github.com/ggml-org/llama.cpp) | `localhost:8080` | run `llama-server -m MODEL.gguf` |
| [Jan](https://jan.ai) | `localhost:1337` | start its Local API Server in Settings |
| [vLLM](https://docs.vllm.ai) | `localhost:8000` | run `vllm serve MODEL` |
| [KoboldCpp](https://github.com/LostRuins/koboldcpp) | `localhost:5001` | start it and load a model |
| [GPT4All](https://www.nomic.ai/gpt4all) | `localhost:4891` | turn on **Enable Local API Server** in its settings |
| [text-generation-webui](https://github.com/oobabooga/text-generation-webui) | `localhost:5000` | start it with `--api` |

- **Running servers** list their models. Models that are already loaded into memory are marked `(loaded)` and come first; they answer straight away, while others are loaded when first used, which can take a while. Embedding models are left out, since they can't chat.
- **Servers that are installed but not running** get a greyed-out line saying how to start them. Servers that aren't installed aren't shown.
- **Other servers:** add any OpenAI-compatible server with `--base-url`. It gets its own section at the top.

Without the menus:

```sh
python run.py chat --provider local                        # the first running server's (loaded) model
python run.py chat --provider local --model gemma4:e4b     # whichever server has this model
python run.py chat --provider local --model gemma4:e4b --offline   # no internet needed for lookups
python run.py chat --base-url http://localhost:8080/v1 --model my-model   # a specific server
```

If no server has the model you asked for, the script warns you and shows which models there are. Small models are less reliable at choosing and calling the tools than the cloud providers: they sometimes give up early, or say they've added words without calling the lookup tool. `/list` always shows what's really in the deck.

The model itself doesn't need internet: the lookups are done by wikt2anki, so a local model gets online Wiktionary definitions like any other model.

### Word frequency

Every model, including local ones, can check how common words are. The data comes from [wordfreq](https://github.com/rspeer/wordfreq), which is installed with the other requirements and works offline for about 40 languages, including English, French, Spanish, German, Japanese and Chinese. You can ask for things like:

- "the 30 most common Spanish verbs"
- "which of these words are worth learning first: ..."
- "French words for food, but only common ones"

wordfreq's data was collected up to 2021 and isn't updated any more, so very new words show up as rare. Checking single Japanese or Chinese words needs extra packages (`mecab-python3`/`ipadic` or `jieba`); lists of the most common words work without them.

### Web search

Every model, including local ones, can also search the web and read web pages. This is for things the dictionary and frequency lists can't answer, for example:

- "find the vocabulary list for chapter 3 of Assimil Spanish and add those words"
- "what slang do Mexican teenagers use for 'cool'?"
- "search for the RAE's list of the most common Spanish words"

The chat shows each search and page as it happens (`searching the web: ...`, `reading https://...`). Searches use [Exa](https://exa.ai)'s free hosted search, and pages are read with [Jina Reader](https://jina.ai/reader), falling back to Exa if Jina can't get a page. Neither needs an account or an API key. Both are free services with rate limits, so a search can occasionally fail; the AI is told why and passes it on. Long pages are sent to the AI 8,000 characters at a time, so small models aren't flooded.

The search query and page addresses are sent to Exa and Jina. Only public web addresses are allowed, never addresses on your computer or home network. To turn web access off, use `--no-web`.

This code is adapted from the web channel of [Agent Reach](https://github.com/Panniantong/Agent-Reach) (MIT License) and lives in `wikt2anki/web/`.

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
- **Custom flashcards** such as “Write and add five question-and-answer cards about when to use the Spanish subjunctive.” The model writes both sides and adds them directly, without a dictionary lookup. These cards are labeled “Custom card” and can be previewed with `/preview` and exported alongside vocabulary cards.

The AI can only save `.apkg` or `.tsv` files, and only in the folder you ran the script from. Each message sent to the AI costs a small amount of API usage (or one of your free daily requests on OpenRouter). To leave, type `quit`. If you quit with unsaved changes, the script tells you.

### Sharing a chat log

Each new chat writes a timestamped `.jsonl` file in `data/chat-logs/` (or `chat-logs/` inside `WIKT2ANKI_DATA`). Type `/log` to see the exact path. To report an issue, attach that file and describe what you expected to happen. You can read it in a text editor first.

Logging starts after sign-in and draft selection. The file includes the provider and model, your messages, AI replies, tool calls and results, command output, and errors. Each event is written as it happens, so you can share a partial log if chat stalls. Messages and tool results can contain personal text or filenames. The app masks configured provider keys. Use `python run.py chat --no-log` to turn logging off for a session.

### Continuing a previous conversation

Type `/history` to list saved conversations locally. Use `/continue` for a recap of the latest saved conversation, or `/continue` followed by a filename to select an older session.

`/continue` shares an excerpt of the selected conversation with the current model, including when you use a cloud provider. Mentioning a previous conversation in an ordinary message does not automatically attach it. Selecting one chat does not grant access to all other logs.

During this chat the model can read more of the selected log, including tool results, in small pages. This works across providers and with `--no-log`. To bring back the actual cards too, start chat with `--resume` and select the corresponding log.

Type `/clear` to start fresh in the same chat. It erases the current session’s saved transcript and clears the model’s conversation, including any attached log or compaction summary. New messages go into the same log file when logging is enabled. Your deck, drafts, and other sessions’ logs are kept.

### Long conversations

By default, chat shortens older history at **83% of the selected model’s context window**, including during tool calls. For a 65,536-token window, the default trigger is 54,395 tokens. Type `/autocompact` to see your setting, `/autocompact 90` to change it to 90%, or `/autocompact default` to restore 83%. You can choose any whole percentage from 1 to 100. The setting takes effect on the next model request and is saved for future chats under `WIKT2ANKI_DATA` (default `data/`). Use `/autocompact off` to compact only when the provider rejects an oversized request.

Where a counting endpoint is available, the app checks the upcoming prompt with its system instructions and tools. Otherwise it checks the provider’s reported input and output token usage before the next request. It keeps your current message, recent exchanges, excerpts of earlier goals, and a note about the deck. Large tool results can be abbreviated. A terminal notice shows when compaction happens, and the full events stay in the chat log when logging is enabled.

The app detects the configured window from model or server metadata, with published defaults for recognized OpenAI models. For a server that omits its window size, pass the token capacity explicitly, for example `python run.py chat --context-window 32768`. Until the capacity is known, chat relies on overflow recovery.

Compaction runs locally on the messages sent to the model. The saved JSONL transcript retains the full recorded messages and tool results. If the provider still rejects the request for exceeding its context window, chat tries a shorter history. If the current message and required instructions alone are too large, chat asks you to split the message or use a larger model. You can still save the deck.

### Commands

Chat automatically checkpoints your deck under `WIKT2ANKI_DATA` (default `data/`) as you edit. Online lookups save each change immediately. Offline lookups save every 100 changes and at the end of the batch, including when you press Ctrl+C.

Interactive startup offers to resume the latest draft. Use `python run.py chat --resume` to restore it directly, or pass the draft ID printed when you exit. The draft includes selected meanings and examples. Use `--no-draft` to skip deck checkpoints. Use `/save` to export an Anki package or TSV.

You can also change the deck yourself with commands. They don't use the AI, so they're instant, free, and keep working if your key stops working. Type `/help` to see them:

| Command | What it does |
|---|---|
| `/add es: hola, gracias, buenos días` | Look up words and add them. The prefix (`es:`, `fr:`, ...) picks the language; without one, `/add` uses the language of the last lookup. |
| `/card es: gracias \| thank you` | Add a custom card without a lookup. The first vertical bar separates the front from the answer. Existing cards with the same front and language are kept. |
| `/add-file words.txt` | Look up words from a text file, one per line, like `deck -f`. Lookups may go online. |
| `/remove-file words.txt` | Remove the words listed in a text file. `/add` and `/remove` treat words as literal text even when a file has the same name. |
| `/remove gracias` | Remove words (`/remove es: hola` if the word is in the deck in more than one language). |
| `/list` | Show the words in the deck. |
| `/undo`, `/redo` | Step through the last 20 deck edits in this session. Each command or AI turn counts as one edit, even if it changed many cards. A new edit clears redo. Exported files and your known-word list are independent of undo. |
| `/auto on` | Opt in to automatic replies to recognized batch prompts. This is off by default. Use `/auto off` to stop automatic replies. |
| `/preview es: banco` | Show the front, numbered meanings, examples and source. Use `/preview` alone for the last word added, or `/preview --reverse es: banco` to check the reverse question. |
| `/keep es: banco 2` | Choose which meanings to export. Use `2,3` to keep several or `all` to restore them. The numbers stay the same after editing. |
| `/mine es: episode.srt` | Choose words from Spanish or English subtitles (`es:` or `en:`). The exported card includes the original sentence, filename and timestamp. Enter cancels before lookup. |
| `/known es: casa, perro` | Remember known words across decks. List them with `/known es:` or remove one with `/unlearn es: casa`. Suggestions and subtitle mining skip known words. Explicit `/add` still works. |
| `/cloze fr: pomme` | Choose an example or subtitle sentence, enter the exact text to hide, and choose an occurrence if it repeats. Saving as `.apkg` adds a separate fill-in-the-blank note. |
| `/pronounce es: casa` | Add Spanish IPA and an available recording. Choose a regional variant when offered. The first lookup uses Kaikki and Wikimedia Commons, then caches the result for offline reuse. The `.apkg` includes the recording and credits. |
| `/save words.apkg` | Save the deck as an Anki package, or as `.tsv`. Use `/save --reverse words.apkg` to include definition → word cards. |
| `/send My deck` | Send cards straight into a running Anki desktop via AnkiConnect (defaults to `Wiktionary Vocabulary`; use `/send --reverse My deck` for reverse cards). Marks the deck saved only if every card succeeds. |
| `/languages`, `/download es`, `/update` | Manage the languages for offline lookups (see [Offline mode](#offline-mode)). |
| `/update app` | Update wikt2anki from GitHub. |

Separate words with commas. Spaces work too when there are no phrases (`/add perro gato`). The AI is told about changes you make with commands the next time you send it a message.

## Desktop app

Launch the standalone desktop interface (styled after the GNOME 2 Human Interface Guidelines 2.32):

```sh
python run.py gui              # native desktop window (falls back to browser)
python run.py gui --browser    # force opening in the default web browser
```

The first time you run `python run.py gui`, `run.py` automatically installs the GUI dependencies from `requirements-gui.txt` into `.venv` (tracked with a separate stamp file so CLI commands stay lightweight).

- **Linux download note:** On Linux, `pywebview` uses the Qt WebEngine backend (`PyQt6` and `PyQt6-WebEngine`), which downloads roughly ~100–200 MB of Qt libraries the first time you run `python run.py gui`.
- **Browser fallback:** If no graphical display is available (for example over SSH or on a headless machine) or the native webview backend cannot start, wikt2anki prints the reason and serves the GUI on `127.0.0.1` (a free local port), opening it in your default browser.
- **Single window:** Because deck tools keep session state in memory, only one window or tab can edit the deck at a time. Ownership is claimed only when a browser window's live WebSocket connects (so plain HTTP requests and reloads never lock you out), released on disconnect, and the newest window wins: the previous window stops receiving updates and shows a notice allowing you to reload and take over.
- **What works:** Commands-only mode works with no API key (`/add`, `/card`, `/remove`, `/save`, `/send`, `/undo`, `/redo`, etc.). Open **Edit → Preferences** to switch between online and offline dictionary modes or configure an AI provider (`claude`, `openai`, `gemini`, `openrouter`, or a local server) and save API keys to `.env`. The right-top card preview renders front and back inside a sandboxed `<iframe srcdoc>` using the same `CARD_CSS` and templates as `.apkg` exports. Saved drafts are offered on startup and via **Deck → Open Draft...**.
- **Keyboard shortcuts:** Standard `Ctrl` shortcuts work (`Ctrl+N`, `Ctrl+O`, `Ctrl+S`, `Shift+Ctrl+S`, `Ctrl+M`, `Ctrl+Q`, `Ctrl+Z`, `Shift+Ctrl+Z`, `Delete` outside text fields, `F1` for help, `Escape` to cancel a running task). Native GTK underline mnemonics (`Alt+letter`) are best-effort in web views because browsers and Qt WebEngine do not reliably expose them.

## Offline mode

You can look words up without internet access, using a copy of Wiktionary from [kaikki.org](https://kaikki.org/). Kaikki publishes Wiktionary already converted to JSON.

Each language comes from English Wiktionary, so the definitions are always in English. For example, Spanish gives you the Spanish words with their English definitions.

**1. Download the languages you want.** In the chat, or from the command line:

```sh
/download es                          # in the chat; also /download Spanish, /download Galician
python run.py dictionary download es fr      # from the command line
```

This downloads the language's file from kaikki.org with a progress bar and adds it to `data/wiktionary.db`. Spanish is about 100 MB and takes under a minute; English is about 530 MB. The downloaded file is deleted afterwards, because the database holds the data. Downloading a language you already have does nothing, so you can't fetch the same data twice by accident.

**2. Check for updates now and then.** kaikki.org refreshes its data regularly. The `dumps` table in the database remembers the date of the data you installed, so the app can compare it with kaikki.org's without downloading anything:

```sh
/languages                            # table of your languages: ✓ up to date or ↑ update available
/update                               # update every language that has newer data
/update es fr                         # update only these
```

The same commands work as `python run.py dictionary languages` and `python run.py dictionary update`. If an update fails or you cancel it with Ctrl+C, the language keeps its old data.

Languages you built before dates were recorded show "date unknown" until you update them. If their kaikki file is still in the `data` folder and matches the current one on kaikki.org, the date is filled in automatically.

<details>
<summary>Building from a file yourself</summary>

You can also download a file from kaikki.org yourself and build it, for example the all-language extract `raw-wiktextract-data.jsonl.gz` (about 3 GB) from the [raw data page](https://kaikki.org/dictionary/rawdata.html):

```sh
python run.py dictionary build raw-wiktextract-data.jsonl.gz --lang fr --lang en
```

A filtered rebuild replaces the requested languages only. If any requested language has no usable entries or the input can't be read completely, the rebuild fails and the previous entries are kept. Without `--lang`, the file replaces the entire database. Languages built this way have no recorded date.

</details>

**3. Use `--offline`:**

```sh
python run.py dictionary lookup pomme --lang fr                          # quick check
python run.py deck chat pomme maison --lang fr --offline
python run.py chat --offline                                          # the AI still needs internet,
python run.py chat --offline --provider local                         # unless you use a local model
```

If a language isn't in your database, its words are looked up on online Wiktionary instead, and the chat says so. The mode menu shows which languages your database has.

Offline cards are a little different from online ones:

- **Examples:** foreign-language examples include their English translation, for example "manger une pomme — eat an apple".
- **Capitalisation:** if a word isn't found as typed, the lookup tries other capitalisations, so `haus` finds `Haus`.
- **Inflected forms:** databases built with newer versions store `form_of` links and follow inflected forms to their dictionary form just like online lookups. Existing databases have no lemma info until rebuilt.
- **Up to date:** the data is only as current as your download. `/languages` shows how old it is and whether kaikki.org has newer data.

`data/wiktionary.db` and the downloaded files are large. `.gitignore` keeps them out of git. To keep the data somewhere else, set the `WIKT2ANKI_DATA` environment variable to a folder.

Older versions kept `wiktionary.db` in the project folder. The first command that uses the new default database copies the committed data into it using SQLite. This requires disk space for a second copy. Commands that explicitly select the original file continue to use it. After migration, the two databases update independently.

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

If a deck name, word or language code contains `__` or starts or ends with `_`, its note ID may differ from older exports to avoid collisions. Back up your Anki collection and check for duplicates when re-importing those decks.

Running with and without `--reverse` uses two different note types. Pick one setting for each deck and keep using it.

### `.apkg`, `--tsv`, or `--anki` (AnkiConnect)

- **`.apkg`** (the default) includes the note type, its styling (with light and night mode support for both word and cloze cards) and the deck. Importing it is a single step.
- **`--tsv`** writes plain text with three columns: Word, Definition (as semantic HTML using headings, numbered lists and blockquotes so it stays readable unstyled) and Source. Use it if you want to map the columns onto your own note type when you import. Anki 2.1.54 and later read the header lines in the file and set the separator and HTML options for you.
- **`--anki` / `/send`** sends cards straight into a running Anki desktop using the [AnkiConnect](https://ankiweb.net/shared/info/2055492159) add-on (code `2055492159`), without writing a file. By default it connects to `http://127.0.0.1:8765`; you can override this with `ANKICONNECT_URL`, but only local loopback addresses (`http://127.0.0.1`, `http://localhost`, or `http://[::1]`) are allowed. It creates the deck and note type if they are missing (never modifying an existing note type), uploads cached pronunciation audio before adding cards, and checks reachability before running `deck` lookups.
  - **Mixing `.apkg` and AnkiConnect:** notes created via AnkiConnect receive Anki-generated GUIDs instead of the `.apkg` GUIDs. Sending repeatedly through AnkiConnect matches existing notes in the same deck and note type by their `Word` field and updates their `Definition` and `Source` fields, avoiding duplicates for AnkiConnect-to-AnkiConnect sends. However, mixing `.apkg` imports and AnkiConnect for the same deck can create duplicate notes.

In both formats, Wiktionary source URLs are exported as clickable "Wiktionary" links; custom cards keep plain text sources.

For same-spelling words in multiple languages, use `.apkg` for repeat imports. TSV has no note IDs: select **Duplicate** for existing notes when importing a new multilingual TSV to keep both entries.

## Project layout

```
run.py                  sets up .venv and runs a command: chat, gui, deck or dictionary
requirements.txt
requirements-gui.txt    optional desktop GUI dependencies (installed on `run.py gui`)
data/                   the offline dictionary (wiktionary.db), not in git
tests/                  unit and end-to-end tests: python run.py -m unittest discover tests
wikt2anki/
  __main__.py           python -m wikt2anki <command>
  ui.py                 pluggable prompt frontend and OutputRouter
  gui/                  standalone NiceGUI desktop app (GNOME 2 HIG style)
    app.py                NiceGUI windows, menus, toolbar, dialogs, shortcuts
    model.py              framework-free view-model, prompt bridge, session guard
    theme.py              GNOME 2 HIG palette and CSS overrides
  deck.py               the deck command
  wordlist.py           reading and deduplicating words for deck and chat
  cards.py              writing .apkg and .tsv files
  anki_connect.py       sending cards to a running Anki desktop via AnkiConnect
  paths.py              where the data and .env are kept
  app_update.py         /update app
  chat/                 the chat command
    app.py                start-up and the chat loop
    tools.py              the deck being built and the tools the AI can call
    commands.py           /add, /remove, /save, ...
    edits.py              session undo and redo
    providers.py          Claude, OpenAI, Gemini, OpenRouter: clients, keys, tool loops
    local.py              finding local model servers
    auth.py               the .env file and OpenRouter browser login
    tui.py                arrow-key menus and the welcome screen
  dictionary/           where definitions and word data come from
    wiktionary.py         online lookups
    offline.py            the offline database
    downloads.py          kaikki.org downloads and updates
    frequency.py          word frequencies (wordfreq)
    cli.py                the dictionary command
  web/                  web search and page reading (adapted from Agent Reach)
    exa.py                search
    reader.py             reading pages
    urls.py               only public addresses are allowed
    common.py             errors and size-capped requests
```

## Limitations

- **Definitions come only from English Wiktionary.** The script uses Wiktionary's REST definition API, which exists only on en.wiktionary.org. Other wikis respond with HTTP 501, so `--wiki fr` and similar values make every word fail.
- **Reverse cards** show the selected definitions on the question side and reveal the word and its examples on the answer side. A dictionary gloss can itself mention the word. Use `/preview --reverse` to check it.
- **Rate limits.** Online lookups run up to `--workers` requests at a time (default `3`, max `3`) and enforce `--delay` seconds (default `0.25`) between request starts across all workers, staying within Wikimedia's published limits. If Wiktionary still responds with "too many requests" (HTTP 429), all workers pause for the time the server asks for, up to 60 seconds, and the request is retried once. If you see repeated errors, increase `--delay` or lower `--workers`.
- **Only the first definitions are used.** The script takes the first `--max-defs` definitions in page order. If all of those are inflected-form definitions (such as "simple past of go"), it also looks up up to two dictionary forms (one level deep) and appends up to `--max-defs` definitions for each, labelled with the dictionary form (e.g. `VERB — GO`), unless `--no-follow-forms` is passed. To get more definitions for the word itself, raise `-n`.

## Acknowledgements

All definitions and examples come from [Wiktionary](https://www.wiktionary.org/) under [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/). Each card's Source field links back to its page. If you share a deck made with this script, keep that attribution.

Word frequencies come from [wordfreq](https://github.com/rspeer/wordfreq) by Robyn Speer. The web search code in `wikt2anki/web/` is adapted from [Agent Reach](https://github.com/Panniantong/Agent-Reach), MIT License; its license is in `wikt2anki/web/LICENSE-agent-reach`.
