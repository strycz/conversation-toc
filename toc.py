#!/usr/bin/env python3
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
from datetime import datetime
from typing import Any

import claude_code

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

# Antigravity CLI renders submitted user prompts in bold blue (38;5;4) at col 0:
#   \x1b[0m\x1b[1m\x1b[38;5;4m> prompt text...\x1b[0m
AGY_PROMPT_RE = re.compile(r"^(?:\x1b\[0m)?\x1b\[1m\x1b\[38;5;4m>\s+(.+?)(?:\x1b\[0m)?$")
AGY_CONT_RE = re.compile(r"^(?:\x1b\[0m)?\x1b\[1m\x1b\[38;5;4m(\s+.*?)(?:\x1b\[0m)?$")

# Generic fallback for other CLIs (Claude Code, Codex, etc.)
FALLBACK_PROMPT_RE = re.compile(r"^(?:❯|›)\s+(.+)$")

# ANSI Color Palette for TOC items
C_RESET = "\033[0m"
C_BOLD = "\033[1m"
C_NUM = "\033[1;38;5;75m"         # Soft sky blue badge (#01)
C_DATE = "\033[38;5;180m"        # Warm sand / apricot date
C_TIME = "\033[1;38;5;222m"      # Soft golden cream time
C_ICON = "\033[1;38;5;214m"       # Vibrant orange prompt arrow ❯
C_TEXT = "\033[1;38;5;255m"       # Crisp bold white for questions
C_CMD_BADGE = "\033[1;38;5;208m" # Orange lightning for commands ⚡
C_MUTED = "\033[38;5;244m"       # Subtle slate gray
C_BOTTOM_NUM = "\033[1;38;5;78m" # Mint green
C_BOT_LBL = "\033[1;38;5;157m"   # Soft mint green
C_BOT_ICON = "\033[1;38;5;78m"


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def socket_call(method: str, params: dict[str, Any]) -> dict[str, Any]:
    sock_path = os.environ.get("HERDR_SOCKET_PATH")
    if not sock_path:
        raise RuntimeError("HERDR_SOCKET_PATH is not set")

    req = {"id": f"toc:{method}", "method": method, "params": params}
    payload = (json.dumps(req) + "\n").encode("utf-8")

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.connect(sock_path)
        s.sendall(payload)
        chunks = []
        while True:
            data = s.recv(65536)
            if not data:
                break
            chunks.append(data)
            if b"\n" in data:
                break

    raw = b"".join(chunks).decode("utf-8", errors="replace").splitlines()[0]
    resp = json.loads(raw)
    if "error" in resp and resp["error"]:
        raise RuntimeError(f"{method} failed: {resp['error']}")
    return resp.get("result", {})


def resolve_target_pane_id() -> str:
    if os.environ.get("TOC_TARGET_PANE_ID"):
        return os.environ["TOC_TARGET_PANE_ID"]

    ctx_raw = os.environ.get("HERDR_PLUGIN_CONTEXT_JSON", "")
    if ctx_raw:
        try:
            ctx = json.loads(ctx_raw)
            for key in ("pane_id", "focused_pane_id"):
                val = ctx.get(key)
                if isinstance(val, str) and val:
                    return val
            pane = ctx.get("pane")
            if isinstance(pane, dict) and isinstance(pane.get("pane_id"), str):
                return pane["pane_id"]
        except json.JSONDecodeError:
            pass

    if os.environ.get("HERDR_PANE_ID"):
        return os.environ["HERDR_PANE_ID"]

    res = socket_call("pane.current", {})
    pane = res.get("pane", {})
    return pane.get("pane_id", "")


def extract_prompts(ansi_lines: list[str]) -> list[dict[str, Any]]:
    prompts: list[dict[str, Any]] = []
    n = len(ansi_lines)
    i = 0

    # Pass 1: Antigravity CLI exact bold-blue prompt detection
    while i < n:
        m = AGY_PROMPT_RE.match(ansi_lines[i])
        if m:
            start_idx = i
            parts = [strip_ansi(m.group(1)).strip()]
            j = i + 1
            while j < n:
                cm = AGY_CONT_RE.match(ansi_lines[j])
                if cm:
                    cont_text = strip_ansi(cm.group(1)).strip()
                    # Skip slash-command result lines like "⎿  Model set to ..."
                    if cont_text.startswith("⎿"):
                        break
                    if cont_text:
                        parts.append(cont_text)
                    j += 1
                elif ansi_lines[j] == "" and j + 1 < n and AGY_CONT_RE.match(ansi_lines[j + 1]):
                    # Multi-paragraph user prompt separated by a blank line
                    j += 1
                else:
                    break

            full_text = " ".join(p for p in parts if p)
            prompts.append({"line_idx": start_idx, "text": full_text})
            i = j
        else:
            i += 1

    if prompts:
        return prompts

    # Pass 2: Fallback for other CLI agents (e.g. Claude Code / Codex)
    for idx, line in enumerate(ansi_lines):
        plain = strip_ansi(line).rstrip()
        m = FALLBACK_PROMPT_RE.match(plain)
        if m:
            text = m.group(1).strip()
            # Claude Code's agent picker ("❯ ⏺ main") is not a question
            if text and not text.startswith("⏺"):
                prompts.append({"line_idx": idx, "text": text})

    return prompts


def load_transcript_inputs(pane_info: dict[str, Any]) -> list[dict[str, Any]]:
    session_id = pane_info.get("agent_session", {}).get("value")
    if not session_id:
        return []

    candidates = [
        os.path.expanduser(
            f"~/.gemini/antigravity-cli/brain/{session_id}/.system_generated/logs/transcript.jsonl"
        ),
        os.path.expanduser(f"~/.gemini/antigravity-cli/brain/{session_id}/transcript.jsonl"),
    ]

    for path in candidates:
        if not os.path.exists(path):
            continue
        inputs: list[dict[str, Any]] = []
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if not line.strip():
                        continue
                    d = json.loads(line)
                    if d.get("type") == "USER_INPUT":
                        content = d.get("content", "")
                        m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.DOTALL)
                        req_text = m.group(1).strip() if m else content.strip()
                        cat = d.get("created_at")
                        date_str = ""
                        time_str = ""
                        if cat:
                            try:
                                dt = datetime.fromisoformat(cat.replace("Z", "+00:00")).astimezone()
                                date_str = dt.strftime("%Y-%m-%d")
                                time_str = dt.strftime("%H:%M:%S")
                            except Exception:
                                parts = cat[:19].split("T")
                                date_str = parts[0] if parts else ""
                                time_str = parts[1] if len(parts) > 1 else ""
                        inputs.append({"text": req_text, "date_str": date_str, "time_str": time_str})
            if inputs:
                return inputs
        except Exception:
            pass

    return []


def compute_offset(line_idx: int, max_offset: int, total_lines: int) -> int:
    offset = max_offset - line_idx + (1 if line_idx > 0 else 0)
    return max(0, min(max_offset, offset))


def format_entry(num: int, text: str, is_cmd: bool, date_str: str, time_str: str) -> str:
    """One aligned, coloured list row (the timestamp column is 19 characters wide)."""
    summary = re.sub(r"\s+", " ", text).strip()
    if len(summary) > 110:
        summary = summary[:107] + "..."
    badge = f"{C_NUM}#{num:02d}{C_RESET}"
    if date_str and time_str:
        ts_col = f"{C_DATE}{date_str}{C_RESET} {C_TIME}{time_str}{C_RESET}"
    elif is_cmd:
        ts_col = f"{C_MUTED}─── command ───────{C_RESET}"
    else:
        ts_col = f"{C_MUTED}   (no timestamp)  {C_RESET}"
    if is_cmd:
        return f"{badge}  {ts_col}  {C_CMD_BADGE}⚡{C_RESET}  {C_MUTED}{summary}{C_RESET}"
    return f"{badge}  {ts_col}  {C_ICON}❯{C_RESET}  {C_TEXT}{summary}{C_RESET}"


def bottom_entry() -> str:
    return (
        f"{C_BOTTOM_NUM} ↓ {C_RESET}  {C_BOT_LBL}[LIVE BOTTOM]{C_RESET}        "
        f"{C_BOT_ICON}⇲{C_RESET}  {C_MUTED}Jump back to live conversation at bottom{C_RESET}"
    )


def run_fzf(entries: list[str], preview_cmd: str) -> str:
    """Show the list; returns the selected line, or '' when cancelled."""
    cmd = [
        "fzf",
        "--ansi",
        "--delimiter=\t",
        "--with-nth=3..",
        "--layout=reverse",
        "--border=rounded",
        "--border-label= 📚 Conversation Table of Contents ",
        "--border-label-pos=3",
        "--prompt= 🔍 Filter > ",
        "--header= [Enter] Jump to question   [Esc] Cancel\n",
        "--color=dark",
        "--color=border:#89b4fa,label:#89b4fa,header:#a6adc8,prompt:#f38ba8,pointer:#f5c2e7,hl:#fab387,hl+:#f9e2af",
        "--preview",
        preview_cmd,
        "--preview-window=down:55%:wrap",
        "--preview-label= 📖 Preview ",
        "--preview-label-pos=3",
    ]
    proc = subprocess.run(cmd, input="\n".join(entries) + "\n", text=True, stdout=subprocess.PIPE)
    if proc.returncode != 0 or not proc.stdout.strip():
        return ""
    return proc.stdout.splitlines()[0]


def claude_popup(pane_id: str, path: str) -> int:
    transcript = claude_code.Transcript(path)
    transcript.update()
    questions = transcript.questions
    if not questions:
        print("No questions in this Claude Code conversation yet.")
        input("Press Enter to close...")
        return 0
    if not shutil.which("fzf"):
        print("fzf is required for Conversation TOC popup (brew install fzf).", file=sys.stderr)
        input("Press Enter to close...")
        return 1

    # Newest first: the latest questions are the ones Claude Code can still scroll to
    entries = [f"-1\t0\t{bottom_entry()}"]
    for i in range(len(questions) - 1, -1, -1):
        q = questions[i]
        entries.append(f"{i}\t0\t{format_entry(i + 1, q['text'], q['is_cmd'], q['date_str'], q['time_str'])}")
    preview = f"{shlex.quote(sys.executable)} {shlex.quote(os.path.abspath(__file__))} --preview {shlex.quote(path)} {{1}}"
    selected = run_fzf(entries, preview)
    if not selected:
        return 0

    idx = int(selected.split("\t", 1)[0])
    nav = claude_code.Navigator(pane_id, socket_call)
    if idx < 0:
        nav.go_bottom()
        return 0
    result = nav.go(questions, idx)
    if result in ("unreachable", "no-mode"):
        # Claude Code no longer shows turns from before a compaction: show the saved text here instead
        if result == "unreachable":
            nav.go_bottom()
        pager = shutil.which("less")
        text = f"[Not in Claude Code's view any more, shown from the saved transcript. q closes]\n\n{transcript.turn_text(idx)}\n"
        if pager:
            subprocess.run([pager, "-R"], input=text, text=True)
        else:
            print(text)
            input("Press Enter to close...")
    return 0


def print_preview(path: str, idx: int) -> int:
    transcript = claude_code.Transcript(path)
    transcript.update()
    print(transcript.turn_text(idx) if 0 <= idx < len(transcript.questions) else "Back to the prompt")
    return 0


def main() -> int:
    if len(sys.argv) == 4 and sys.argv[1] == "--preview":
        return print_preview(sys.argv[2], int(sys.argv[3]))
    herdr = os.environ.get("HERDR_BIN_PATH", "herdr")
    pane_id = resolve_target_pane_id()
    if not pane_id:
        print("Could not determine target Herdr pane.", file=sys.stderr)
        input("Press Enter to close...")
        return 1

    pane_info = socket_call("pane.get", {"pane_id": pane_id}).get("pane", {})
    scroll = pane_info.get("scroll") or {}
    max_offset = int(scroll.get("max_offset_from_bottom", 0))
    viewport_rows = int(scroll.get("viewport_rows", 40))
    total_rows = max(viewport_rows, max_offset + viewport_rows)

    # Claude Code in fullscreen rendering: no scrollback in the pane, use its transcript instead
    if max_offset == 0:
        path = claude_code.find_transcript({**pane_info, "pane_id": pane_id}, herdr)
        if path:
            return claude_popup(pane_id, path)

    read_out = subprocess.check_output(
        [herdr, "pane", "read", pane_id, "--source", "recent", "--lines", str(total_rows), "--ansi"],
        text=True,
    )
    ansi_lines = read_out.splitlines()
    prompts = extract_prompts(ansi_lines)

    if not prompts:
        print(f"No user prompts found in pane {pane_id}.")
        input("Press Enter to close...")
        return 0

    if not shutil.which("fzf"):
        print("fzf is required for Conversation TOC popup (brew install fzf).", file=sys.stderr)
        input("Press Enter to close...")
        return 1

    # Load timestamps from session transcript
    transcript_inputs = load_transcript_inputs(pane_info)

    # Write scrollback to a temp file for fzf preview
    with tempfile.NamedTemporaryFile("w", prefix="herdr-toc-", suffix=".ansi", delete=False) as tf:
        preview_file = tf.name
        tf.write("\n".join(ansi_lines) + "\n")

    try:
        entries: list[str] = []
        transcript_idx = 0

        for num, p in enumerate(prompts, start=1):
            line_idx = p["line_idx"]
            offset = compute_offset(line_idx, max_offset, len(ansi_lines))
            raw_text = p["text"]
            is_cmd = raw_text.startswith("/")

            date_str = ""
            time_str = ""

            if not is_cmd and transcript_inputs:
                clean_p = re.sub(r"\W+", "", raw_text.lower())
                for j in range(transcript_idx, len(transcript_inputs)):
                    clean_inp = re.sub(r"\W+", "", transcript_inputs[j]["text"].lower())
                    if clean_p[:20] and (clean_p[:20] in clean_inp or clean_inp[:20] in clean_p):
                        date_str = transcript_inputs[j]["date_str"]
                        time_str = transcript_inputs[j]["time_str"]
                        transcript_idx = j + 1
                        break

            entries.append(f"{offset}\t{line_idx + 1}\t{format_entry(num, raw_text, is_cmd, date_str, time_str)}")

        entries.append(f"0\t{len(ansi_lines)}\t{bottom_entry()}")

        preview_cmd = (
            "start={2}; "
            "end=$((start + 40)); "
            f"sed -n \"${{start}},${{end}}p\" {preview_file!r}"
        )

        selected = run_fzf(entries, preview_cmd)
        if not selected:
            return 0

        target_offset = int(selected.split("\t", 1)[0])
        socket_call("pane.scroll", {"pane_id": pane_id, "offset_from_bottom": target_offset})
        return 0
    finally:
        try:
            os.unlink(preview_file)
        except OSError:
            pass


if __name__ == "__main__":
    sys.exit(main())
