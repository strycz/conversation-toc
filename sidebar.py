#!/usr/bin/env python3
import json
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import termios
import tty
from datetime import datetime
from typing import Any, Optional

import claude_code

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
AGY_PROMPT_RE = re.compile(r"^(?:\x1b\[0m)?\x1b\[1m\x1b\[38;5;4m>\s+(.+?)(?:\x1b\[0m)?$")
AGY_CONT_RE = re.compile(r"^(?:\x1b\[0m)?\x1b\[1m\x1b\[38;5;4m(\s+.*?)(?:\x1b\[0m)?$")
FALLBACK_PROMPT_RE = re.compile(r"^(?:❯|›)\s+(.+)$")
SGR_RE = re.compile(r"^\x1b\[<(\d+);(\d+);(\d+)([mM])")
CSI_RE = re.compile(r"^\x1b\[[0-9;?]*[A-Za-z~]")

# Colors
C_RESET = "\033[0m"
C_BOLD = "\033[1m"
C_DIM = "\033[2m"

C_NUM = "\033[1;38;5;75m"         # Soft sky blue
C_DATE = "\033[38;5;180m"        # Warm sand / apricot
C_TIME = "\033[1;38;5;222m"      # Soft golden cream
C_ICON = "\033[1;38;5;214m"       # Orange ❯
C_TEXT = "\033[1;38;5;255m"       # Bold white
C_CMD = "\033[38;5;208m"         # Orange ⚡
C_MUTED = "\033[38;5;244m"       # Slate gray
C_BORDER = "\033[38;5;111m"      # Soft blue border
C_TITLE = "\033[1;38;5;153m"      # Bright pastel blue title
C_SEL_BG = "\033[48;5;237m"      # Highlighted row background
C_ACCENT = "\033[1;38;5;213m"     # Pink/magenta accent
C_GREEN = "\033[1;38;5;78m"       # Mint green


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def truncate(text: str, max_len: int) -> str:
    if len(text) > max_len:
        return text[: max_len - 1] + "…"
    return text


def socket_call(method: str, params: dict[str, Any]) -> dict[str, Any]:
    sock_path = os.environ.get("HERDR_SOCKET_PATH")
    if not sock_path:
        raise RuntimeError("HERDR_SOCKET_PATH is not set")

    req = {"id": f"sidebar:{method}", "method": method, "params": params}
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


def extract_prompts(ansi_lines: list[str]) -> list[dict[str, Any]]:
    prompts: list[dict[str, Any]] = []
    n = len(ansi_lines)
    i = 0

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
                    if cont_text.startswith("⎿"):
                        break
                    if cont_text:
                        parts.append(cont_text)
                    j += 1
                elif ansi_lines[j] == "" and j + 1 < n and AGY_CONT_RE.match(ansi_lines[j + 1]):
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
        os.path.expanduser(f"~/.gemini/antigravity-cli/brain/{session_id}/.system_generated/logs/transcript.jsonl"),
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
                        date_str, time_str = "", ""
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


def parse_input_bytes(data: bytes) -> list[tuple[Any, ...]]:
    s = data.decode("utf-8", errors="replace")
    events: list[tuple[Any, ...]] = []
    i = 0
    n = len(s)
    while i < n:
        if s[i] == "\x1b":
            # Check SGR mouse first
            m_sgr = SGR_RE.match(s[i:])
            if m_sgr:
                btn = int(m_sgr.group(1))
                y = int(m_sgr.group(3))
                act = m_sgr.group(4)
                i += len(m_sgr.group(0))
                if act == "M":
                    if btn == 0:
                        events.append(("mouse_click", y))
                    elif btn == 64:
                        events.append(("up",))
                    elif btn == 65:
                        events.append(("down",))
                continue

            # Check specific keys
            if s[i : i + 3] == "\x1b[A":
                events.append(("up",))
                i += 3
                continue
            if s[i : i + 3] == "\x1b[B":
                events.append(("down",))
                i += 3
                continue
            if s[i : i + 3] == "\x1b[H":
                events.append(("home",))
                i += 3
                continue
            if s[i : i + 3] == "\x1b[F":
                events.append(("end",))
                i += 3
                continue

            # Skip any other generic CSI sequence
            m_csi = CSI_RE.match(s[i:])
            if m_csi:
                i += len(m_csi.group(0))
                continue

            # Bare escape or unknown escape
            i += 1
        else:
            ch = s[i]
            if ch in ("j", "J"):
                events.append(("down",))
            elif ch in ("k", "K"):
                events.append(("up",))
            elif ch in ("q", "Q"):
                events.append(("quit",))
            elif ch in ("\r", "\n", " "):
                events.append(("jump",))
            elif ch in ("r", "R"):
                events.append(("refresh",))
            elif ch == "g":
                events.append(("home",))
            elif ch == "G":
                events.append(("end",))
            i += 1
    return events


class SidebarApp:
    def __init__(self, target_pane_id: str, my_pane_id: str, tab_id: str):
        self.target_pane_id = target_pane_id
        self.my_pane_id = my_pane_id
        self.tab_id = tab_id
        self.herdr = os.environ.get("HERDR_BIN_PATH", "herdr")

        self.items: list[dict[str, Any]] = []
        self.selected_idx = 0
        self.scroll_top = 0
        self.status_msg = "Ready. [j/k] scroll | [q] close"
        self.should_quit = False
        self.pending_jump = False
        self.plugin_id = os.environ.get("HERDR_PLUGIN_ID", "conversation-toc")
        self._last_layout_sig: tuple[Any, ...] = ()
        self.transcript: Optional[claude_code.Transcript] = None  # set for fullscreen Claude Code
        self.nav = claude_code.Navigator(target_pane_id, socket_call)

    def ensure_docked_to_target(self) -> None:
        """Keep this TOC sidebar glued directly to the right edge of its target pane."""
        if not self.my_pane_id or not self.target_pane_id:
            return
        try:
            layout = socket_call("pane.layout", {"pane_id": self.target_pane_id}).get("layout") or {}
        except Exception:
            return

        if layout.get("zoomed"):
            return

        panes = layout.get("panes") or []
        by_id = {p.get("pane_id"): p for p in panes if p.get("pane_id")}
        target = by_id.get(self.target_pane_id)
        mine = by_id.get(self.my_pane_id)
        if not target or not mine:
            return

        t_rect = target.get("rect") or {}
        m_rect = mine.get("rect") or {}
        tx, ty, tw, th = t_rect.get("x", 0), t_rect.get("y", 0), t_rect.get("width", 0), t_rect.get("height", 0)
        mx, my, mw, mh = m_rect.get("x", 0), m_rect.get("y", 0), m_rect.get("width", 0), m_rect.get("height", 0)

        # Already docked directly to the right of target_pane with matching height
        if abs(mx - (tx + tw)) <= 1 and abs(my - ty) <= 1 and abs(mh - th) <= 1:
            return

        sig = tuple(sorted((p.get("pane_id"), tuple((p.get("rect") or {}).values())) for p in panes))
        if sig == self._last_layout_sig:
            return
        self._last_layout_sig = sig

        # Case 1: Horizontal split inserted another pane between target and TOC at the same row/height
        if abs(my - ty) <= 1 and abs(mh - th) <= 1:
            for p in panes:
                pid = p.get("pane_id")
                if pid in (self.target_pane_id, self.my_pane_id):
                    continue
                r = p.get("rect") or {}
                if abs(r.get("x", -99) - (tx + tw)) <= 1 and abs(r.get("y", -99) - ty) <= 1 and abs(r.get("height", -99) - th) <= 1:
                    try:
                        socket_call("pane.swap", {"source_pane_id": self.my_pane_id, "target_pane_id": pid})
                    except Exception:
                        pass
                    return

        # Case 2: Vertical split left TOC spanning full tab height instead of target's height.
        # First check if a newer TOC for this exact target pane is already docked next to it;
        # if so, just close this stale one instead of spawning another.
        expected_label = f"TOC · {self.target_pane_id}"
        try:
            all_panes = socket_call("pane.list", {}).get("panes") or []
            for p in all_panes:
                pid = p.get("pane_id")
                if pid and pid != self.my_pane_id and p.get("label") == expected_label:
                    other = by_id.get(pid)
                    if other:
                        or_rect = other.get("rect") or {}
                        if abs(or_rect.get("x", -99) - (tx + tw)) <= 1 and abs(or_rect.get("y", -99) - ty) <= 1 and abs(or_rect.get("height", -99) - th) <= 1:
                            self.should_quit = True
                            return
        except Exception:
            pass

        # Re-split directly off target_pane and close this old full-height sidebar.
        if tw >= 24 and (abs(mh - th) > 1 or abs(my - ty) > 1):
            try:
                res = socket_call(
                    "plugin.pane.open",
                    {
                        "plugin_id": self.plugin_id,
                        "entrypoint": "sidebar",
                        "placement": "split",
                        "direction": "right",
                        "target_pane_id": self.target_pane_id,
                        "focus": False,
                        "env": {
                            "TOC_TARGET_PANE_ID": self.target_pane_id,
                            "TOC_TAB_ID": self.tab_id,
                        },
                    },
                )
                plugin_pane = res.get("plugin_pane") or {}
                new_pane = plugin_pane.get("pane") or res.get("pane") or {}
                new_id = new_pane.get("pane_id", "")
                if new_id:
                    try:
                        socket_call("pane.rename", {"pane_id": new_id, "label": expected_label})
                        socket_call("pane.resize", {"pane_id": self.target_pane_id, "direction": "right", "amount": 0.18})
                    except Exception:
                        pass
                # Always close the old full-height sidebar once replacement has been spawned
                self.should_quit = True
            except Exception:
                pass

    def refresh_data(self) -> bool:
        try:
            pane_info = socket_call("pane.get", {"pane_id": self.target_pane_id}).get("pane", {})
            scroll = pane_info.get("scroll") or {}
            max_offset = int(scroll.get("max_offset_from_bottom", 0))
            viewport_rows = int(scroll.get("viewport_rows", 40))
            total_rows = max(viewport_rows, max_offset + viewport_rows)

            path = claude_code.find_transcript({**pane_info, "pane_id": self.target_pane_id}, self.herdr) if max_offset == 0 else None
            if path:
                return self.refresh_from_transcript(path)
            self.transcript = None

            read_out = subprocess.check_output(
                [self.herdr, "pane", "read", self.target_pane_id, "--source", "recent", "--lines", str(total_rows), "--ansi"],
                text=True,
            )
            ansi_lines = read_out.splitlines()
            prompts = extract_prompts(ansi_lines)
            transcript_inputs = load_transcript_inputs(pane_info)

            new_items: list[dict[str, Any]] = []
            transcript_idx = 0

            for num, p in enumerate(prompts, start=1):
                line_idx = p["line_idx"]
                offset = compute_offset(line_idx, max_offset, len(ansi_lines))
                raw_text = p["text"]
                is_cmd = raw_text.startswith("/")
                date_str, time_str = "", ""

                if not is_cmd and transcript_inputs:
                    clean_p = re.sub(r"\W+", "", raw_text.lower())
                    for j in range(transcript_idx, len(transcript_inputs)):
                        clean_inp = re.sub(r"\W+", "", transcript_inputs[j]["text"].lower())
                        if clean_p[:20] and (clean_p[:20] in clean_inp or clean_inp[:20] in clean_p):
                            date_str = transcript_inputs[j]["date_str"]
                            time_str = transcript_inputs[j]["time_str"]
                            transcript_idx = j + 1
                            break

                new_items.append({
                    "num": num,
                    "offset": offset,
                    "text": raw_text,
                    "is_cmd": is_cmd,
                    "date_str": date_str,
                    "time_str": time_str,
                    "line_idx": line_idx,
                })

            # Add Live Bottom entry
            new_items.append({
                "num": 0,
                "offset": 0,
                "text": "Live conversation bottom",
                "is_cmd": False,
                "date_str": "",
                "time_str": "",
                "is_bottom": True,
                "line_idx": len(ansi_lines),
            })

            changed = (len(new_items) != len(self.items))
            self.items = new_items
            if self.selected_idx >= len(self.items):
                self.selected_idx = max(0, len(self.items) - 1)
            return changed
        except Exception as e:
            err_msg = str(e)
            if "pane_not_found" in err_msg:
                self.should_quit = True
                return False
            self.status_msg = f"Refresh err: {err_msg[:30]}"
            return False

    def refresh_from_transcript(self, path: str) -> bool:
        if self.transcript is None or self.transcript.path != path:
            self.transcript = claude_code.Transcript(path)
            self.nav.at = None
            self.items = []
        self.transcript.update()
        questions = self.transcript.questions
        if self.items and len(self.items) == len(questions) + 1:
            return False
        follow = not self.items or self.selected_idx == len(self.items) - 1  # stay on the live bottom entry
        self.items = [{**q, "num": i + 1, "offset": 0, "line_idx": 0} for i, q in enumerate(questions)]
        self.items.append({
            "num": 0, "offset": 0, "text": "Live conversation bottom", "is_cmd": False,
            "date_str": "", "time_str": "", "is_bottom": True, "line_idx": 0,
        })
        self.selected_idx = len(self.items) - 1 if follow else min(self.selected_idx, len(self.items) - 1)
        return True

    def jump_in_claude(self, item: dict[str, Any]) -> None:
        assert self.transcript is not None
        if item.get("is_bottom"):
            self.nav.go_bottom()
            self.status_msg = "✓ Back at the prompt"
            return
        result = self.nav.go(self.transcript.questions, item["num"] - 1)
        self.status_msg = {
            "ok": f"✓ #{item['num']:02d} (Ctrl+o in chat: back to prompt)",
            "near": f"≈ Closest place to #{item['num']:02d}",
            "unreachable": f"#{item['num']:02d} is compacted: read it in the popup",
            "no-mode": "Claude Code did not open its transcript view",
        }[result]

    def render(self) -> None:
        cols, rows = shutil.get_terminal_size((45, 30))
        lines: list[str] = []

        # Header (2 rows)
        q_count = len(self.items) - 1 if self.items else 0
        title = f"📚 Conversation TOC ({q_count})"
        header_text = f" {C_TITLE}{truncate(title, cols - 2)}{C_RESET}"
        border_top = f"{C_BORDER}{'─' * (cols - 1)}{C_RESET}"
        lines.append(header_text)
        lines.append(border_top)

        # Footer reserve: 4 rows (border, hints, selected preview, status)
        list_rows = max(3, rows - 6)

        # Adjust scroll_top to keep selected_idx visible
        if self.selected_idx < self.scroll_top:
            self.scroll_top = self.selected_idx
        elif self.selected_idx >= self.scroll_top + list_rows:
            self.scroll_top = self.selected_idx - list_rows + 1

        # Visible items
        visible = self.items[self.scroll_top : self.scroll_top + list_rows]

        for i, item in enumerate(visible):
            actual_idx = self.scroll_top + i
            is_sel = (actual_idx == self.selected_idx)
            cursor_plain = "▶ " if is_sel else "  "

            if item.get("is_bottom"):
                plain_prefix = f"{cursor_plain} ↓  ⇲ "
                avail = max(5, cols - 1 - len(plain_prefix))
                txt_part = truncate("[LIVE BOTTOM]", avail)

                cursor_col = f"{C_ACCENT}▶{C_RESET} " if is_sel else "  "
                row_content = f"{cursor_col}{C_GREEN} ↓ {C_RESET} {C_GREEN}⇲{C_RESET} {C_MUTED}{txt_part}{C_RESET}"
                plain_total = len(plain_prefix) + len(txt_part)
            else:
                num_str = f"#{item['num']:02d}"
                time_s = item["time_str"] or ""
                date_s = item["date_str"] or ""

                if item["is_cmd"]:
                    ts_plain = "cmd" if cols < 55 else "── cmd ──"
                    icon_plain = "⚡"
                    plain_prefix = f"{cursor_plain}{num_str} {ts_plain} {icon_plain} "
                    avail = max(5, cols - 1 - len(plain_prefix))
                    txt_part = truncate(item["text"], avail)

                    cursor_col = f"{C_ACCENT}▶{C_RESET} " if is_sel else "  "
                    badge_col = f"{C_NUM}{num_str}{C_RESET}"
                    ts_col = f"{C_MUTED}{ts_plain}{C_RESET}"
                    icon_col = f"{C_CMD}⚡{C_RESET}"
                    txt_col = f"{C_MUTED}{txt_part}{C_RESET}"
                    row_content = f"{cursor_col}{badge_col} {ts_col} {icon_col} {txt_col}"
                    plain_total = len(plain_prefix) + len(txt_part)
                else:
                    if cols >= 62 and date_s and time_s:
                        ts_plain = f"{date_s[5:]} {time_s}"
                        ts_col = f"{C_DATE}{date_s[5:]}{C_RESET} {C_TIME}{time_s}{C_RESET}"
                    elif time_s:
                        ts_plain = time_s
                        ts_col = f"{C_TIME}{time_s}{C_RESET}"
                    else:
                        ts_plain = "--:--:--"
                        ts_col = f"{C_MUTED}--:--:--{C_RESET}"

                    icon_plain = "❯"
                    plain_prefix = f"{cursor_plain}{num_str} {ts_plain} {icon_plain} "
                    avail = max(5, cols - 1 - len(plain_prefix))
                    clean_raw = re.sub(r"\s+", " ", item["text"]).strip()
                    txt_part = truncate(clean_raw, avail)

                    cursor_col = f"{C_ACCENT}▶{C_RESET} " if is_sel else "  "
                    badge_col = f"{C_NUM}{num_str}{C_RESET}"
                    icon_col = f"{C_ICON}❯{C_RESET}"
                    txt_col = f"{C_TEXT}{txt_part}{C_RESET}"
                    row_content = f"{cursor_col}{badge_col} {ts_col} {icon_col} {txt_col}"
                    plain_total = len(plain_prefix) + len(txt_part)

            if is_sel:
                pad = " " * max(0, cols - 1 - plain_total)
                row_content = f"{C_SEL_BG}{row_content}{pad}{C_RESET}"

            lines.append(row_content)

        # Pad empty rows if fewer items than list_rows
        while len(lines) < 2 + list_rows:
            lines.append("")

        # Footer
        border_bot = f"{C_BORDER}{'─' * (cols - 1)}{C_RESET}"
        lines.append(border_bot)

        # Hints
        hints = " [j/k] Live scroll  [q] Close"
        lines.append(f"{C_MUTED}{truncate(hints, cols - 1)}{C_RESET}")

        # Selected item preview
        if self.items and 0 <= self.selected_idx < len(self.items):
            cur = self.items[self.selected_idx]
            if cur.get("is_bottom"):
                preview = " Target: Live bottom of active chat"
            else:
                clean_preview = re.sub(r"\s+", " ", cur["text"]).strip()
                preview = f" #{cur['num']:02d}: {clean_preview}"
            preview_trunc = truncate(preview, cols - 1)
            lines.append(f"{C_NUM}{preview_trunc}{C_RESET}")
        else:
            lines.append("")

        # Status line
        status_trunc = truncate(f" {self.status_msg}", cols - 1)
        lines.append(f"{C_GREEN}{status_trunc}{C_RESET}")

        # Draw frame atomically
        buf = "\033[H" + "\r\n".join(l + "\033[K" for l in lines[:rows])
        sys.stdout.write(buf)
        sys.stdout.flush()

    def jump_to_selected(self) -> None:
        if not self.items or self.selected_idx < 0 or self.selected_idx >= len(self.items):
            return
        item = self.items[self.selected_idx]
        target_offset = item["offset"]
        try:
            if self.transcript is not None:
                self.jump_in_claude(item)
                return
            socket_call("pane.scroll", {"pane_id": self.target_pane_id, "offset_from_bottom": target_offset})
            if item.get("is_bottom"):
                self.status_msg = "✓ Scrolled to live bottom"
            else:
                self.status_msg = f"✓ Jumped to #{item['num']:02d}"
        except Exception as e:
            self.status_msg = f"Scroll err: {str(e)[:25]}"

    def handle_event(self, event: tuple[Any, ...]) -> None:
        kind = event[0]
        if kind == "quit":
            self.should_quit = True
        elif kind == "down":
            if self.selected_idx < len(self.items) - 1:
                self.selected_idx += 1
                self.pending_jump = True
        elif kind == "up":
            if self.selected_idx > 0:
                self.selected_idx -= 1
                self.pending_jump = True
        elif kind == "home":
            self.selected_idx = 0
            self.pending_jump = True
        elif kind == "end":
            self.selected_idx = max(0, len(self.items) - 1)
            self.pending_jump = True
        elif kind == "jump":
            self.pending_jump = True
        elif kind == "refresh":
            self.refresh_data()
            self.status_msg = "✓ Refreshed questions"
        elif kind == "mouse_click":
            row = event[1]  # clicked terminal row (1-based)
            list_start_y = 3  # row 1 is title, row 2 is border
            list_rows = max(3, shutil.get_terminal_size().lines - 6)
            clicked_row = row - list_start_y
            if 0 <= clicked_row < list_rows:
                target_idx = self.scroll_top + clicked_row
                if target_idx < len(self.items):
                    self.selected_idx = target_idx
                    self.pending_jump = True
            # Clicking anywhere else (header, footer, border) does NOT close!

    def run(self) -> None:
        # Ensure this sidebar pane is labeled with its target pane ID (per-pane association)
        if self.my_pane_id and self.target_pane_id:
            try:
                socket_call("pane.rename", {"pane_id": self.my_pane_id, "label": f"TOC · {self.target_pane_id}"})
            except Exception:
                pass

        # Enter alternate screen, hide cursor, enable SGR mouse clicks
        sys.stdout.write("\033[?1049h\033[?25l\033[?1000h\033[?1006h")
        sys.stdout.flush()

        fd = sys.stdin.fileno()
        old_attr = termios.tcgetattr(fd)
        tty.setraw(fd)

        try:
            self.refresh_data()
            self.render()

            tick = 0
            while not self.should_quit:
                r, _, _ = select.select([sys.stdin], [], [], 0.6)
                if r:
                    data = os.read(fd, 1024)
                    if not data:
                        break
                    events = parse_input_bytes(data)
                    self.pending_jump = False
                    for ev in events:
                        self.handle_event(ev)
                        if self.should_quit:
                            break
                    if self.pending_jump and not self.should_quit:
                        self.jump_to_selected()
                    self.render()
                else:
                    tick += 1
                    self.ensure_docked_to_target()
                    if self.should_quit:
                        break
                    # Refresh conversation prompts every ~1.8s
                    if tick % 3 == 0 and self.refresh_data():
                        self.render()

        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_attr)
            # Disable mouse, show cursor, leave alternate screen
            sys.stdout.write("\033[?1000l\033[?1006l\033[?25h\033[?1049l")
            sys.stdout.flush()

            # Close self pane ONLY if user explicitly chose to quit
            if self.should_quit and self.my_pane_id:
                try:
                    socket_call("pane.close", {"pane_id": self.my_pane_id})
                except Exception:
                    pass


def main() -> int:
    target_pane_id = os.environ.get("TOC_TARGET_PANE_ID")
    my_pane_id = os.environ.get("HERDR_PANE_ID", "")
    tab_id = os.environ.get("TOC_TAB_ID") or os.environ.get("HERDR_TAB_ID", "")

    if not target_pane_id:
        try:
            res = socket_call("pane.neighbor", {"pane_id": my_pane_id, "direction": "left"})
            target_pane_id = res.get("pane_id", "")
        except Exception:
            pass

    if not target_pane_id:
        print("Error: Could not determine conversation pane.", file=sys.stderr)
        input("Press Enter to close...")
        return 1

    app = SidebarApp(target_pane_id=target_pane_id, my_pane_id=my_pane_id, tab_id=tab_id)
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
