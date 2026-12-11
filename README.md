# Council

![OpenAI, Gemini, and Claude symbols above a ruined city](assets/council-banner.png)

Council sends your prompt to Codex, Gemini (via Google Antigravity), and Claude Code in parallel. A summarizer combines the strongest parts of their replies into one concise answer. Start a prompt with `/goal` to require all three to agree.

## Run on Windows

With Python 3.13 and the Edge WebView2 Runtime installed, run these commands from the repository root in PowerShell.

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\.venv\Scripts\python.exe -m council
```

Open the gear beside **Members** to connect the three CLIs and choose the summarizer’s model and thinking level.
