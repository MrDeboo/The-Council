# Council

Council is a Windows desktop app that sends your prompt to Codex, Gemini through Google Antigravity, and Claude Code in parallel. A summarizer reads your original request and all three replies, then writes one answer. It follows your requested format and aims for the length of the shortest complete reply.

![The OpenAI, Gemini, and Claude symbols glow above figures in a ruined city.](assets/council-banner.png)

## Run on Windows

Council requires the Microsoft Edge WebView2 Runtime. If you have a packaged build, launch `Council.exe`. To run from source, install Python 3.13 and run these commands in PowerShell from the repository root.

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\.venv\Scripts\python.exe -m council
```

Open the gear beside **Members** to connect the three provider CLIs. **Install** opens the setup guide for a missing CLI. **Sign in** starts the provider's login flow. Council uses the accounts you've connected to Codex, Antigravity (`agy.exe`), and Claude Code (`claude.exe`).

## Ask Council

Type your question and press **Enter**. In **Members** settings, choose each member's **Model** and **Thinking** level. The **Summarizer** row controls who writes the final answer and how much thinking it uses. It defaults to the Codex CLI's default model with medium thinking. Click **Save** to use your choices for the next prompt.

Start a prompt with `/goal` when you want all three members to approve the exact answer before you see it.

```text
/goal Find the simplest fix for this failing test.
```

In this mode a rotating editor drafts the answer. If a member objects, the editor revises it and everyone votes again. The limit defaults to three rounds and can be set from 1 to 99. Council reports when the group reaches the limit without agreement. The next ordinary prompt uses the summarizer again.

Each member's sidebar ring shows the lowest remaining percentage across its reported quota windows. Hover for the individual limits and reset times. Green means connected, red means disconnected, and gray means Council is checking or couldn't verify the connection. A green dot alone means the provider hasn't reported a quota. Council checks at startup, after discussions, when a member's model changes, and every five minutes. **Refresh** in settings updates account readings and the available models.

## Work with a local project

Choose **Open folder** or paste a project folder path into your prompt. Members can list folders, search file names and text, and read UTF-8 files up to 4 MB each. Council shares the project excerpts it reads with the participating providers. Project inspection skips links, common dependency folders, and common credential files. Use **Attach** to include up to 12 specific files totaling 100 KB.

For a proposed edit, open its diff, review it, then click **Apply this file**. Replacing an existing file requires the full original content to have been shared. Council checks the file again before applying the change.

Council stores chat history and settings under `%LOCALAPPDATA%\Council`. It remembers the folder for each chat. A follow-up includes up to eight previous completed exchanges and can inspect the current project files.

## Test and build

With the virtual environment above, run the tests and build the Windows executable from the repository root.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -v
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm Council.spec
```

PyInstaller writes the executable to `dist\Council.exe`. Council uses markdown-it to render answers. [markdown-it license](council/ui/vendor/markdown-it-LICENSE.txt)
