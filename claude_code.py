"""Claude Code support for Conversation TOC.

Claude Code draws the conversation itself on the alternate screen ("fullscreen" rendering), so the
Herdr pane has no scrollback: reading the pane returns one screen and pane.scroll has nothing to move.
Instead, questions come from Claude Code's own session transcript, and jumping uses its transcript
mode (Ctrl+o), where `{` / `}` put the previous / next question at the top of the screen.
"""
import glob
import json
import os
import re
import subprocess
import time
from datetime import datetime
from typing import Any, Callable, Optional

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
MODE_MARKER = "Showing detailed transcript"
NOT_TYPED = ("<task-notification", "<local-command", "<system-reminder", "<bash-stdout", "<bash-stderr", "[Request interrupted")
Socket = Callable[[str, dict], dict]


def config_dir() -> str:
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")


def find_transcript(pane_info: dict[str, Any], herdr: str) -> Optional[str]:
    """Path of the transcript of the Claude Code session running in this pane, if any."""
    if pane_info.get("agent") != "claude":
        return None
    session_id = (pane_info.get("agent_session") or {}).get("value")
    if not session_id:
        # Without the Herdr integration: Claude Code records each running process in sessions/<pid>.json.
        try:
            out = subprocess.check_output(
                [herdr, "pane", "process-info", "--pane", pane_info["pane_id"]], text=True, stderr=subprocess.DEVNULL
            )
            info = json.loads(out)["result"]["process_info"]
        except Exception:
            return None
        pids = [info.get("foreground_process_group_id")] + [p.get("pid") for p in info.get("foreground_processes") or []]
        for pid in pids:
            try:
                with open(os.path.join(config_dir(), "sessions", f"{pid}.json"), encoding="utf-8") as f:
                    session_id = json.load(f).get("sessionId")
            except (OSError, ValueError):
                continue
            if session_id:
                break
    if not session_id:
        return None
    found = glob.glob(os.path.join(glob.escape(config_dir()), "projects", "*", f"{glob.escape(session_id)}.jsonl"))
    return max(found, key=os.path.getmtime) if found else None


def _typed_text(record: dict[str, Any]) -> Optional[str]:
    """What the user typed in this transcript record, or None if it is not a user question."""
    if record.get("isMeta") or record.get("isSidechain") or record.get("isCompactSummary"):
        return None
    kind = record.get("type")
    if kind == "attachment":  # a message typed while Claude was working
        att = record.get("attachment") or {}
        if att.get("type") != "queued_command" or att.get("commandMode") != "prompt":
            return None
        origin, content = att.get("origin"), att.get("prompt")
    elif kind == "user":
        origin, content = record.get("origin"), (record.get("message") or {}).get("content")
    else:
        return None
    if isinstance(origin, dict) and origin.get("kind") != "human":
        return None
    if isinstance(content, list):
        if any(b.get("type") == "tool_result" for b in content if isinstance(b, dict)):
            return None
        content = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    if not isinstance(content, str):
        return None
    text = content.strip()
    name = re.search(r"<command-name>\s*(.*?)\s*</command-name>", text, re.DOTALL)
    if name and text.startswith("<command-"):
        args = re.search(r"<command-args>\s*(.*?)\s*</command-args>", text, re.DOTALL)
        return f"{name.group(1)} {args.group(1) if args else ''}".strip()
    bash = re.match(r"<bash-input>\s*(.*?)\s*</bash-input>", text, re.DOTALL)
    if bash:
        return f"! {bash.group(1)}"
    if not text or text.startswith(NOT_TYPED):
        return None
    return text


class Transcript:
    """Questions of one session. update() reads only what was appended since the last call."""

    def __init__(self, path: str):
        self.path = path
        self.questions: list[dict[str, Any]] = []
        self._pos = 0
        self._seen: set[str] = set()

    def update(self) -> None:
        if os.path.getsize(self.path) < self._pos:
            self.__init__(self.path)
        with open(self.path, "rb") as f:
            f.seek(self._pos)
            for raw in f:
                if not raw.endswith(b"\n"):
                    break  # half-written line: read it again next time
                start, self._pos = self._pos, self._pos + len(raw)
                if b'"user"' not in raw and b'"queued_command"' not in raw:
                    continue
                try:
                    record = json.loads(raw)
                except ValueError:
                    continue
                text = _typed_text(record)
                uid = record.get("uuid") or str(start)
                if text is None or uid in self._seen:
                    continue
                self._seen.add(uid)
                try:
                    when = datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00")).astimezone()
                    date_str, time_str = when.strftime("%Y-%m-%d"), when.strftime("%H:%M:%S")
                except (KeyError, ValueError):
                    date_str = time_str = ""
                self.questions.append({
                    "text": text, "date_str": date_str, "time_str": time_str,
                    "is_cmd": text.startswith(("/", "! ")), "pos": start,
                })

    def turn_text(self, idx: int) -> str:
        """The question and Claude's written answer, for previews."""
        q = self.questions[idx]
        end = self.questions[idx + 1]["pos"] if idx + 1 < len(self.questions) else self._pos
        parts = [f"❯ {q['text']}"]
        with open(self.path, "rb") as f:
            f.seek(q["pos"])
            while f.tell() < end:
                raw = f.readline()
                if not raw:
                    break
                if b'"assistant"' not in raw:
                    continue
                try:
                    record = json.loads(raw)
                except ValueError:
                    continue
                if record.get("type") != "assistant" or record.get("isSidechain"):
                    continue
                for block in (record.get("message") or {}).get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "text" and block.get("text", "").strip():
                        parts.append(block["text"].strip())
        return "\n\n".join(parts)


def _norm(text: str) -> str:
    return re.sub(r"\W+", "", text.lower())


class Navigator:
    """Moves Claude Code's transcript view. Checks the screen after every move instead of trusting counts,
    and sends navigation keys only while transcript mode is confirmed, so nothing is typed into the prompt."""

    def __init__(self, pane_id: str, socket_call: Socket):
        self.pane_id = pane_id
        self.call = socket_call
        self.at: Optional[int] = None

    def _screen(self) -> list[str]:
        res = self.call("pane.read", {"pane_id": self.pane_id, "source": "visible", "format": "text"})
        text = (res.get("read") or res).get("text", "")
        return [ANSI_RE.sub("", l).rstrip() for l in text.splitlines()]

    def in_transcript_mode(self) -> bool:
        return any(MODE_MARKER in l for l in [l for l in self._screen() if l.strip()][-3:])

    def _set_mode(self, on: bool) -> bool:
        if self.in_transcript_mode() == on:
            return True
        self.at = None
        self.call("pane.send_keys", {"pane_id": self.pane_id, "keys": ["ctrl+o"]})
        for _ in range(40):
            time.sleep(0.05)
            if self.in_transcript_mode() == on:
                return True
        return False

    def _top(self) -> str:
        """Question on the first line of the screen ('' if the first line is something else)."""
        first = next((l for l in self._screen() if l.strip()), "")
        return _norm(first[1:]) if first.startswith("❯") else ""

    def _press(self, keys: str) -> str:
        """Send navigation keys; return the top question once the screen has stopped moving."""
        if not self.in_transcript_mode():
            raise RuntimeError("left transcript mode")
        before = self._screen()
        self.call("pane.send_text", {"pane_id": self.pane_id, "text": keys})
        last, same = before, 0
        for tick in range(30):
            time.sleep(0.04)
            now = self._screen()
            same = same + 1 if now == last else 0
            last = now
            if same >= 2 and (now != before or tick >= 7):
                break
        return self._top()

    @staticmethod
    def _is(top: str, question: dict[str, Any]) -> bool:
        return bool(top) and _norm(question["text"]).startswith(top)

    def _locate(self, qs: list[dict[str, Any]]) -> Optional[int]:
        """Go to the end and step up until the questions seen identify one place in the list."""
        self._press("G")
        stops = [i for i, q in enumerate(qs) if not q["is_cmd"]]
        seen: list[str] = []
        for _ in range(8):
            top = self._press("{")
            if not top or (seen and top == seen[-1] and len(seen) > 3):
                continue
            seen.append(top)
            fits = [k for k in range(len(stops) - 1, len(seen) - 2, -1)
                    if all(self._is(t, qs[stops[k - n]]) for n, t in enumerate(seen))]
            if len(fits) == 1 or (fits and len(seen) >= 4):
                return stops[fits[0] - len(seen) + 1]
            if not fits:
                seen = [top]
        # Few questions: the view stopped at the first one before the list became unambiguous.
        fits = [i for i in stops if seen and self._is(seen[-1], qs[i])]
        return fits[0] if fits else None

    def go(self, qs: list[dict[str, Any]], idx: int) -> str:
        """Show question idx. Returns 'ok', 'near' (closest place shown), 'unreachable' or 'no-mode'."""
        if not self._set_mode(True):
            return "no-mode"
        want = idx
        while want > 0 and qs[want]["is_cmd"]:
            want -= 1  # `{` does not stop at /commands: show the question before it
        if self.at is None or self.at >= len(qs) or not self._is(self._top(), qs[self.at]):
            self.at = self._locate(qs)
        if self.at is None:
            return "unreachable"
        for _ in range(6):
            if self.at == want:
                return "ok" if want == idx else "near"
            up = want < self.at
            lo, hi = sorted((want, self.at))
            steps = sum(1 for i in range(lo + (0 if up else 1), hi + (0 if up else 1)) if not qs[i]["is_cmd"])
            before = self._top()
            top = self._press(("{" if up else "}") * max(1, steps))
            if self._is(top, qs[want]):
                self.at = want
                continue
            if not up and (not top or top == before):
                self.at = None  # the last short turns share the final screen, so they cannot reach the top
                shown = [_norm(l[1:]) for l in self._screen() if l.startswith("❯")]
                return "ok" if any(self._is(s, qs[want]) for s in shown) else "near"
            fits = [i for i, q in enumerate(qs) if self._is(top, q) and (want <= i < self.at if up else self.at < i)]
            if not fits:
                break
            self.at = min(fits, key=lambda i: abs(i - want))
        self.at = None
        return "unreachable"

    def go_bottom(self) -> None:
        """Back to the prompt and the end of the conversation."""
        self._set_mode(False)
        self.at = None
