"""The AI chat (the `chat` command).

    app.py        start-up (menus, keys, picking a model) and the chat loop
    tools.py      the deck being built, and the tools the AI can call
    commands.py   /add, /remove, /list, /save, /download, ...
    providers.py  Claude, OpenAI, Gemini, OpenRouter and local servers: clients and keys
    local.py      finding local model servers (Ollama, LM Studio, llama.cpp, ...)
    auth.py       the .env key file and the OpenRouter browser login
    tui.py        the arrow-key menus and the welcome screen
"""
