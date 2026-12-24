# Conversation TOC for Herdr

A Table of Contents plugin for [Herdr](https://herdr.dev) that lets you quickly navigate through past questions and responses in your AI coding agent conversations.

🌐 **Live Demo & Landing Page**: [https://strycz.github.io/conversation-toc](https://strycz.github.io/conversation-toc)

Supports **Antigravity CLI (`agy`)**, **Claude Code**, **Codex**, and any CLI agent running in Herdr.

![Conversation TOC side panel synced with an AI conversation in Herdr](assets/toc-preview.png)

---

## Features

- 📑 **Modal TOC Popup (`prefix + t`)**:
  - Fuzzy-search past questions with [`fzf`](https://github.com/junegunn/fzf).
  - Shows exact question timestamps (`YYYY-MM-DD HH:MM:SS`) pulled from session transcripts.
  - Live split-view preview of the conversation context and answer.
  - Press `Enter` to jump straight to that turn; `Esc` to cancel.
  - Includes a quick jump back to the live prompt (`↓ [LIVE BOTTOM]`).

- 📌 **Persistent Side Panel (`prefix + Shift + T`)**:
  - Docks permanently on the right side of the active pane (~30% split) — **scoped per pane**, so multiple split panes in the same tab can each have their own independent TOC.
  - **Live scroll synchronization**: Moving up/down with `j` / `k` (or arrow keys) automatically scrolls the conversation pane in real-time.
  - **Mouse-native**: Click any question with the mouse to scroll directly to it.
  - **Auto-updating**: Periodically refreshes in the background so newly asked questions appear automatically.
  - Press `q` inside the panel or press `prefix + Shift + T` again to toggle it closed.

- 🖥️ **Claude Code fullscreen rendering**:
  - Claude Code draws the conversation on the alternate screen, so the pane has no scrollback to read or scroll. The TOC reads the questions and timestamps from Claude Code's session transcript instead.
  - Jumping opens Claude Code's transcript mode at the chosen question. Press `Ctrl+o` in the chat (or pick `[LIVE BOTTOM]`) to return to the prompt; a draft you were typing is kept.
  - Questions from before the last compaction are no longer in Claude Code's view: the popup shows their saved text, the side panel says so.
  - No Herdr integration hook is needed.

- 🎨 **Catppuccin-aligned Color Coding**:
  - Color-coded badges (`#01`), warm timestamps, icons (`❯` for questions, `⚡` for commands), and high-contrast text.

---

## Installation

Install directly into Herdr from GitHub:

```bash
herdr plugin install strycz/conversation-toc
```

### Prerequisites

- **Python 3**: Pre-installed on macOS and modern Linux distributions.
- **fzf** (required for the popup mode):
  - macOS: `brew install fzf`
  - Ubuntu/Debian: `sudo apt install fzf`

---

## Configuration

Add the keybindings to your Herdr configuration file (`~/.config/herdr/config.toml`):

```toml
[[keys.command]]
key = "prefix+t"
type = "plugin_action"
command = "conversation-toc.open"
description = "conversation table of contents (popup)"

[[keys.command]]
key = "prefix+shift+t"
type = "plugin_action"
command = "conversation-toc.toggle-sidebar"
description = "toggle conversation table of contents panel"
```

Reload the Herdr server configuration:

```bash
herdr server reload-config
```

---

## Usage

| Shortcut | Description |
| :--- | :--- |
| `Ctrl+b` then `t` | Open the quick-jump TOC modal popup |
| `Ctrl+b` then `Shift+t` | Toggle the persistent TOC side panel |

Inside the Side Panel:
- `j` / `k` or `↓` / `↑`: Move up/down and live-scroll the chat
- `g` / `G`: Jump to the first / last question
- Left-click: Jump directly to clicked question
- `r`: Force-refresh questions
- `q`: Close the panel

---

## License

[MIT](LICENSE)
