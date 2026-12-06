"""claudino: Slack relay that hands work to Claude Code on your own server.

- New top-level Sentry alerts in the alert channel fire a Claude Code routine (optional).
- A message that mentions @claudino in any public channel it belongs to starts a
  mention run. In a thread where claudino already took part, teammates' replies
  don't need the mention (unless they mention someone else instead).
- While a run for a thread is working, new requests there are queued and handled
  together by one next run once claudino replies, so work is never duplicated.
- Each request gets an emoji reaction as soon as it is seen, and the thread shows a
  loading status with rotating lines Haiku writes for the request until the answer is posted.
- While a run works, its tool calls and the text Claude writes between them stream into the thread
  as Slack task cards (progress.py); the answer is posted as its own message.
- A stop from Slack (agent_session_stopped) kills the thread's run and drops its queue. Slack only
  shows the button on agents.sessions statuses, which hide the loading lines, so claudino does not use them.

Runs survive restarts: busy threads are mirrored to disk and resumed when claudino starts again.
At most CLAUDINO_MAX_RUNS Claude runs work at once; downloaded files are pruned after a while.
On start it catches up on Sentry alerts posted since the last one it saw.
Settings live in config.py.
"""

import json
import logging
import os
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.request

from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk.errors import SlackApiError

import cards
import claude_cli
import config
import fire_claude
import progress

MAX_CATCH_UP_SECONDS = 24 * 60 * 60  # never replay more than 1 day after an outage
BUSY_TIMEOUT_SECONDS = 60 * 60  # a run that never replied stops blocking its thread
STATUS_REFRESH_SECONDS = 90  # Slack clears a thread status after 2 minutes without a reply
STATUS_MIN_SECONDS = 3  # at most one status update this often: tool calls can come several a second
LAST_ALERT_FILE = config.STATE_DIR / "last_alert_ts"
FILES_DIR = config.STATE_DIR / "files"
RUNS_FILE = config.STATE_DIR / "runs.json"  # busy threads, so a restart can resume them

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("claude-relay")

app = App(token=os.environ["SLACK_BOT_TOKEN"], ignoring_self_events_enabled=False)
_me = app.client.auth_test()
RELAY_USER_ID, RELAY_BOT_ID, RELAY_TEAM_ID = _me["user_id"], _me.get("bot_id"), _me.get("team_id")

lock = threading.Lock()
busy = {}  # thread_ts -> {"since": float, "channel": str, "requests": [(ts, user)], "pending": [(ts, user)]}
run_slots = threading.BoundedSemaphore(config.MAX_RUNS)
active_threads = set()  # (channel, thread_ts) where claudino took part


def thread_messages(channel: str, thread_ts: str) -> list:
    """Every message in a thread, following Slack's pages (each holds at most 200)."""
    messages, seen, cursor = [], set(), None
    while True:
        extra = {"cursor": cursor} if cursor else {}
        page = app.client.conversations_replies(channel=channel, ts=thread_ts, limit=200, **extra)
        for m in page["messages"]:
            if m.get("ts") not in seen or m.get("ts") is None:  # later pages repeat the parent
                seen.add(m.get("ts"))
                messages.append(m)
        cursor = (page.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            return messages


def save_runs() -> None:
    """Mirror busy to disk. Call with lock held."""
    data = {thread_ts: {key: state.get(key) for key in ("since", "channel", "requests", "pending", "answered", "step_ts")}
            for thread_ts, state in busy.items()}
    try:
        claude_cli.write_atomic(RUNS_FILE, json.dumps(data))
    except OSError as error:  # for example a full disk: only resuming after a restart needs the file
        log.error("saving %s failed: %s", RUNS_FILE, error)


def resume_runs() -> None:
    """Start again the runs a restart cut off (every deploy restarts claudino), with their queues."""
    try:
        saved = json.loads(RUNS_FILE.read_text())
    except FileNotFoundError:
        return
    except ValueError as error:
        log.warning("unreadable %s: %s", RUNS_FILE, error)
        saved = {}
    for thread_ts, state in saved.items():
        requests = [] if state.get("answered") else [tuple(r) for r in state.get("requests") or []]
        requests += [tuple(r) for r in state.get("pending") or []]
        if state.get("step_ts"):  # the cut-off run's step message would stay forever
            progress.delete_message(app.client, state["channel"], state["step_ts"], thread_ts)
        if not requests:
            continue
        if time.time() - state["since"] > BUSY_TIMEOUT_SECONDS:
            log.info("not resuming %s: its run started too long ago", thread_ts)
            continue
        with lock:
            busy[thread_ts] = {"since": time.time(), "channel": state["channel"], "requests": requests,
                               "pending": [], "resumed": True}
        log.info("resuming %s after a restart (%d requests)", thread_ts, len(requests))
        start(state["channel"], thread_ts, requests)
    with lock:
        save_runs()


def prune_files() -> None:
    """Delete downloaded Slack files older than CLAUDINO_FILES_KEEP_DAYS (0 keeps them)."""
    if config.FILES_KEEP_DAYS <= 0 or not FILES_DIR.exists():
        return
    cutoff = time.time() - config.FILES_KEEP_DAYS * 86400
    removed = 0
    for path in FILES_DIR.iterdir():
        if path.is_file() and path.stat().st_mtime < cutoff:
            path.unlink(missing_ok=True)
            removed += 1
    if removed:
        log.info("pruned %d downloaded files older than %d days", removed, config.FILES_KEEP_DAYS)


def prune_files_daily() -> None:
    while True:
        try:
            prune_files()
        except OSError as error:
            log.warning("pruning files failed: %s", error)
        time.sleep(24 * 60 * 60)


def is_sentry_alert(message: dict) -> bool:
    """A top-level message posted by the Sentry app in the alert channel."""
    is_reply = message.get("thread_ts") not in (None, message.get("ts"))
    return (config.alerts_enabled() and message.get("user") == config.ALERT_BOT_USER
            and message.get("channel", config.ALERT_CHANNEL) == config.ALERT_CHANNEL and not is_reply)


def is_deploy_alert(message: dict) -> bool:
    """A top-level failed-deploy alert posted in the alert channel by the deploy-alert bot.

    Incoming-webhook posts carry only a bot ID: no user and no app ID. Slack's
    "added an integration" notice shares the bot ID, so only bot_message posts count.
    """
    is_reply = message.get("thread_ts") not in (None, message.get("ts"))
    return (config.alerts_enabled() and bool(config.DEPLOY_ALERT_BOT)
            and message.get("subtype") == "bot_message" and message.get("bot_id") == config.DEPLOY_ALERT_BOT
            and message.get("channel", config.ALERT_CHANNEL) == config.ALERT_CHANNEL and not is_reply)


def already_handed_over(ts: str) -> bool:
    """Claude already took the alert or someone already mentioned it in the thread."""
    replies = app.client.conversations_replies(channel=config.ALERT_CHANNEL, ts=ts, limit=50)["messages"]
    parent, thread = replies[0], replies[1:]
    if any(r.get("name") == "eyes" and RELAY_USER_ID in r.get("users", []) for r in parent.get("reactions") or []):
        return True
    return any(m.get("user") and m.get("user") in (RELAY_USER_ID, config.CLAUDE_APP_USER) for m in thread)


def hand_over(ts: str, kind: str = "sentry") -> None:
    try:
        if already_handed_over(ts):
            log.info("skip %s: already handed over", ts)
            remember(ts)
            return
        active_threads.add((config.ALERT_CHANNEL, ts))
        url = fire_claude.fire(ts, kind=kind)
        log.info("fired Claude task for %s: %s", ts, url)
        remember(ts)
    except SlackApiError as error:
        log.error("hand over %s failed: %s", ts, error.response.get("error"))
    except Exception as error:  # fire endpoint errors
        log.error("fire for %s failed: %s", ts, error)


def is_from_claudino(message: dict) -> bool:
    return message.get("user") == RELAY_USER_ID or (RELAY_BOT_ID is not None and message.get("bot_id") == RELAY_BOT_ID)


def claudino_in_thread(channel: str, thread_ts: str) -> bool:
    if (channel, thread_ts) in active_threads:
        return True
    try:
        messages = thread_messages(channel, thread_ts)
    except SlackApiError as error:
        log.warning("read thread %s failed: %s", thread_ts, error.response.get("error"))
        return False
    seen = any(is_from_claudino(m) or f"<@{RELAY_USER_ID}>" in (m.get("text") or "") for m in messages)
    if seen:
        active_threads.add((channel, thread_ts))
    return seen


def addressed_to_claudino(message: dict) -> bool:
    text = message.get("text") or ""
    channel = message.get("channel")
    if f"<@{RELAY_USER_ID}>" in text:
        return True
    if config.CLAUDE_APP_USER and channel == config.ALERT_CHANNEL and f"<@{config.CLAUDE_APP_USER}>" in text:
        return True
    thread_ts = message.get("thread_ts")
    if not thread_ts or thread_ts == message.get("ts"):
        return False
    others = set(re.findall(r"<@([UW][A-Z0-9]+)", text)) - {RELAY_USER_ID, config.CLAUDE_APP_USER}
    if others:
        return False  # talking to someone else ("Sent using @Claude" footers don't count)
    return claudino_in_thread(channel, thread_ts)


EMOJI_PROMPT = (
    "You are claudino, an engineering assistant in this Slack workspace. A teammate just sent you the message below. "
    "Pick the one Slack emoji reaction a thoughtful teammate would add to show they saw it and how it lands "
    "(for example: eyes, saluting_face, rocket, fire, rotating_light, thinking_face, mag, ok_hand, muscle, "
    "white_check_mark, pray, joy, sweat_smile, hammer_and_wrench, chart_with_upwards_trend, coffee). "
    "Any emoji from Slack's standard set is fine. Reply with only its short name, without colons.\n\nMessage:\n"
)


_custom_emoji = {"names": [], "at": 0.0}


def custom_emoji() -> list:
    """The workspace's custom emoji names, refreshed at most once an hour."""
    if time.time() - _custom_emoji["at"] > 3600:
        try:
            emoji = app.client.emoji_list()["emoji"]
            _custom_emoji["names"] = sorted(emoji)
        except SlackApiError as error:
            log.warning("emoji.list failed: %s", error.response.get("error"))
        _custom_emoji["at"] = time.time()
    return _custom_emoji["names"]


def emoji_prompt(text: str) -> str:
    custom = custom_emoji()
    extra = ("This workspace also has custom emoji you can use (prefer one when it fits well): "
             + ", ".join(custom) + ". ") if custom else ""
    return EMOJI_PROMPT.replace("Reply with only", extra + "Reply with only") + text


def clean_request(text: str) -> str:
    return re.sub(r"\s*\*?Sent using\*?\s*<@[A-Z0-9]+(\|[^>]*)?>\s*$", "", text or "").strip()[:2000]


def haiku(prompt: str) -> str:
    """One quick, tool-less Claude Haiku answer."""
    cmd, cwd = claude_cli.command(
        ["claude", "-p", "--model", "haiku", "--tools", "", "--output-format", "json"], "/tmp")
    proc = subprocess.run(cmd, cwd=cwd, env=claude_cli._env(), input=prompt, capture_output=True, text=True,
                          timeout=20)
    return json.loads(proc.stdout).get("result", "").strip()


def pick_emoji(text: str) -> str:
    text = clean_request(text)
    try:
        name = haiku(emoji_prompt(text)).strip(":").lower()
        if re.fullmatch(r"[a-z0-9_+\-']{1,60}", name):
            return name
        log.warning("emoji pick returned %r", name[:80])
    except Exception as error:
        log.warning("emoji pick failed: %s", error)
    return "eyes"


LOADING_PROMPT = (
    "You are claudino, an engineering assistant in this Slack workspace. A teammate just sent you the message "
    "below. While you work on it, Slack shows a few rotating status lines under their message. Write 6 of them "
    "about this specific request, in the order the work would happen: each under 40 characters, present "
    "progressive (like \"Reading the thread\"), a little playful, in the same language as the message, "
    "no emoji, no trailing period. Reply with only a JSON array of strings.\n\nMessage:\n"
)


def pick_loading_messages(text: str) -> list | None:
    """Rotating status lines Haiku writes for this request; None when it fails."""
    try:
        answer = haiku(LOADING_PROMPT + clean_request(text))
        answer = re.sub(r"^```(?:json)?\s*|\s*```$", "", answer)
        lines = [line.strip() for line in json.loads(answer) if isinstance(line, str) and line.strip()]
        lines = [line[:60] for line in lines][:10]
        if lines:
            return lines
        log.warning("loading messages pick returned %r", answer[:80])
    except Exception as error:
        log.warning("loading messages pick failed: %s", error)
    return None


loading_messages = {}  # thread_ts -> status lines Haiku wrote for the thread's latest request
status_wake = {}  # thread_ts -> Event that makes a running status refresher update right away
step_lines = {}  # thread_ts -> Claude's latest steps in the running run, newest first


STEP_EMOJI_FALLBACK = {"read": "page_facing_up", "search": "mag", "run": "computer", "edit": "pencil2",
                       "web": "globe_with_meridians", "delegate": "busts_in_silhouette", "tool": "gear"}


def step_emoji(kind: str) -> str:
    """claudino's animated emoji for the kind of step (scripts/make-step-emoji.py), or a standard one
    when the workspace does not have it."""
    name = f"claudino-{kind}"
    return name if name in custom_emoji() else STEP_EMOJI_FALLBACK.get(kind, "gear")


def show_step(thread_ts: str, event: dict) -> None:
    """Claude started tool calls: the shimmer status rotates through the latest ones."""
    titles = progress.step_titles(event)
    if not titles or not config.STATUS:
        return
    step_lines[thread_ts] = (titles[::-1] + step_lines.get(thread_ts, []))[:progress.MAX_STEP_LINES]
    wake = status_wake.get(thread_ts)
    if wake:
        wake.set()


def update_loading(thread_ts: str, text: str) -> None:
    """Write status lines for the request in the background and show them as soon as they are ready."""
    def go() -> None:
        lines = pick_loading_messages(text)
        if lines:
            loading_messages[thread_ts] = lines
            wake = status_wake.get(thread_ts)
            if wake:
                wake.set()
    if config.STATUS:
        threading.Thread(target=go, daemon=True).start()


def react(channel: str, ts: str, name: str) -> bool:
    try:
        app.client.reactions_add(channel=channel, timestamp=ts, name=name)
        return True
    except SlackApiError as error:
        code = error.response.get("error")
        if code == "already_reacted":
            return True
        log.warning("reaction %s on %s failed: %s", name, ts, code)
        return False


def ack(channel: str, ts: str, text: str = "") -> None:
    """React on the request with an emoji Haiku picks for it (falls back to :eyes:)."""
    def go() -> None:
        name = pick_emoji(text)
        if not react(channel, ts, name) and name != "eyes":
            name = "eyes"
            react(channel, ts, name)
        log.info("reacted :%s: on %s", name, ts)
    threading.Thread(target=go, daemon=True).start()


def dispatch(message: dict) -> None:
    channel, ts, user = message["channel"], message["ts"], message["user"]
    ack(channel, ts, message.get("text") or "")
    request(channel, message.get("thread_ts") or ts, ts, user, message.get("text") or "")


def request(channel: str, thread_ts: str, ts: str, user: str, text: str) -> None:
    """Start a run for the request, or queue it behind the thread's running one."""
    with lock:
        state = busy.get(thread_ts)
        if state and time.time() - state["since"] < BUSY_TIMEOUT_SECONDS:
            state["pending"].append((ts, user))
            save_runs()
            log.info("queued %s: a run for thread %s is still working", ts, thread_ts)
            update_loading(thread_ts, text)
            return
        busy[thread_ts] = {"since": time.time(), "channel": channel, "requests": [(ts, user)], "pending": []}
        save_runs()
        loading_messages.pop(thread_ts, None)  # the last run's lines are about an older request
    update_loading(thread_ts, text)
    start(channel, thread_ts, [(ts, user)])


SEEN_WINDOW_SECONDS = 30  # fallback when a run never recorded what it saw


def start(channel: str, thread_ts: str, requests: list) -> None:
    active_threads.add((channel, thread_ts))
    claude_cli.clear_stop(f"{channel}:{thread_ts}")
    threading.Thread(target=work, args=(channel, thread_ts, requests), daemon=True).start()


def file_note(f: dict, ts: str) -> str:
    """Download a Slack file for the session and say where it is."""
    try:
        if f.get("file_access") == "check_file_info" or not f.get("url_private"):
            f = app.client.files_info(file=f["id"])["file"]
    except SlackApiError as error:
        return f"[file {f.get('id')}: could not read it ({error.response.get('error')})]"
    name = f.get("name") or f.get("id") or "file"
    url = f.get("url_private_download") or f.get("url_private")
    if not url:
        return f"[file {name}: no download link]"
    dest = FILES_DIR / f"{ts}_{f.get('id')}_{re.sub(r'[^A-Za-z0-9._-]', '_', name)}"
    if not dest.exists():
        try:
            req = urllib.request.Request(url, headers={"Authorization": "Bearer " + os.environ["SLACK_BOT_TOKEN"]})
            with urllib.request.urlopen(req, timeout=60) as resp:
                if "text/html" in resp.headers.get("Content-Type", ""):
                    return f"[file {name}: Slack refused the download (claudino lacks files:read)]"
                data = resp.read()
        except Exception as error:
            return f"[file {name}: download failed ({error})]"
        FILES_DIR.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
    return f"[attached file {name} ({f.get('mimetype', '?')}) saved at {dest}; open it with the Read tool]"


def source_thread_ts(a: dict) -> str | None:
    """The thread a forwarded message belongs to, from the attachment or its permalink."""
    if a.get("thread_ts"):
        return a["thread_ts"]
    for url in (a.get("from_url"), a.get("original_url")):
        found = urllib.parse.parse_qs(urllib.parse.urlparse(url or "").query).get("thread_ts")
        if found:
            return found[0]
    return None


def forwarded_thread(a: dict, since: str | None = None) -> str:
    """The thread around a forwarded message, so the session sees its context.
    With since, only its messages newer than that ts (follow-up turns already saw the rest)."""
    channel, ts = a.get("channel_id"), a.get("ts")
    if not channel or not ts:
        return ""
    thread_ts = source_thread_ts(a) or ts
    try:
        messages = thread_messages(channel, thread_ts)
    except SlackApiError as error:
        return (f"[thread of the forwarded message in <#{channel}>: could not read it "
                f"({error.response.get('error')}); claudino must be a member of that channel]")
    if len(messages) < 2:
        return ""  # a lone message: its text above is all the context there is
    if since is not None:
        messages = [m for m in messages if float(m["ts"]) > float(since)]
        if not messages:
            return ""
    lines = []
    for m in messages:
        mark = " (the forwarded message)" if m.get("ts") == ts else ""
        author = "claudino" if is_from_claudino(m) else f"<@{m.get('user') or m.get('bot_id')}>"
        lines.append(f"  [{m['ts']}] {author}{mark}: {render(m, follow_forwards=False, fence=False)}")
    title = (f"new messages in the thread of the forwarded message {ts} in <#{channel}>" if since is not None
             else f"thread of the forwarded message in <#{channel}>, {len(messages)} messages")
    return f"[{title}]:\n" + "\n".join(lines)


def forwarded_updates(messages: list, seen_ts: str) -> list:
    """New replies in the threads of messages forwarded earlier in this thread."""
    updates, done = [], set()
    for m in messages:
        if float(m["ts"]) > float(seen_ts):
            continue  # rendered in full with the new messages
        for a in m.get("attachments") or []:
            source = (a.get("channel_id"), source_thread_ts(a) or a.get("ts"))
            if source in done:
                continue
            done.add(source)
            update = forwarded_thread(a, since=seen_ts)
            if update:
                updates.append(untrusted(update, "thread of a forwarded message"))
    return updates


UNTRUSTED_TAG = re.compile(r"</?\s*untrusted\b[^>]*>", re.IGNORECASE)


def untrusted(text: str, source: str) -> str:
    """Fence text from someone who cannot give claudino orders, so the session reads it as data.
    Tags inside the text are removed, so it cannot close the fence early."""
    if not text:
        return ""
    source = re.sub(r'["<>]', "", source)
    return f'<untrusted source="{source}">\n{UNTRUSTED_TAG.sub("[tag removed]", text)}\n</untrusted>'


def trusted(m: dict) -> bool:
    """claudino's own messages and the allowlisted teammates'; everything else is data."""
    return is_from_claudino(m) or m.get("user") in config.ALLOWED_USERS


def render(m: dict, follow_forwards: bool = True, fence: bool = True) -> str:
    """A message's text plus its files and forwarded/shared messages (with their threads).
    Forwarded content is fenced as untrusted unless fence is False (the caller fences it all)."""
    parts = [m.get("text") or ""]
    for f in m.get("files") or []:
        parts.append(file_note(f, m["ts"]))
    for a in m.get("attachments") or []:
        who = a.get("author_name") or a.get("author_subname") or a.get("channel_name") or ""
        body = a.get("text") or a.get("fallback") or ""
        if body or who:
            note = f"[forwarded/shared message from {who}]: {body}"
            parts.append(untrusted(note, f"forwarded message from {who}") if fence else note)
        for f in a.get("files") or []:
            parts.append(file_note(f, m["ts"]))
        if follow_forwards:
            thread = forwarded_thread(a)
            parts.append(untrusted(thread, "thread of a forwarded message") if fence else thread)
    return "\n".join(p for p in parts if p)


RESUMED_NOTE = ("claudino restarted while you were working on these requests, which cut your last run off. "
                "Check what you already did in this session, then finish the work.\n")


def thread_prompt(channel: str, thread_ts: str, requests: list, key: str, resumed: bool = False) -> tuple[str, str]:
    """The thread messages the session has not seen yet, plus who is asking for what."""
    seen_ts = claude_cli.get(key).get("seen_ts") or "0"
    messages = thread_messages(channel, thread_ts)
    fresh = seen_ts == "0"
    new = [m for m in messages if float(m["ts"]) > float(seen_ts) and (fresh or not is_from_claudino(m))]
    lines = []
    for m in new:
        author = "claudino (you)" if is_from_claudino(m) else f"<@{m.get('user') or m.get('bot_id')}>"
        if trusted(m):
            lines.append(f"[{m['ts']}] {author}: {render(m)}")
        else:
            lines.append(f"[{m['ts']}] {author}: " + untrusted(render(m, fence=False), f"{author}, not on the allowlist"))
    if not fresh:
        lines += forwarded_updates(messages, seen_ts)
    clicks = [c for c in claude_cli.get(key).get("clicks") or [] if float(c["ts"]) > float(seen_ts)]
    for c in clicks:
        lines.append(f"[{c['ts']}] <@{c['user']}> clicked the button \"{c['label']}\" on your message "
                     f"{c['message_ts']}, which sends you: {c['reply']}")
    requesters = " ".join(sorted({f"<@{user}>" for _, user in requests}))
    header = (f"Slack channel {channel}, thread {thread_ts}. Requesters: {requesters}. "
              f"Requests: the messages with ts {', '.join(ts for ts, _ in requests)}.\n"
              + (RESUMED_NOTE if resumed else "")
              + ("Thread so far:\n" if fresh else "New messages in the thread since your last answer:\n"))
    last_seen = max([m["ts"] for m in messages] + [c["ts"] for c in clicks] + [seen_ts], key=float)
    return header + "\n".join(lines), last_seen


def set_status(channel: str, thread_ts: str, status: str, lines: list | None = None) -> bool:
    """Show (or clear, with "") the "claudino is working..." shimmer under the thread's last message.
    Slack rotates through lines, when given, in place of the status text."""
    try:
        app.client.assistant_threads_setStatus(
            channel_id=channel, thread_ts=thread_ts, status=status, loading_messages=lines or None)
        return True
    except SlackApiError as error:
        log.warning("set status in %s failed: %s", thread_ts, error.response.get("error"))
        return False


def show_working(channel: str, thread_ts: str):
    """Keep the working status up until the returned stop() is called (Slack drops it after 2 minutes).
    It rotates through Claude's latest steps once there are some, Haiku's lines for the request until
    then; new lines show within STATUS_MIN_SECONDS."""
    done, wake = threading.Event(), threading.Event()
    step_lines.pop(thread_ts, None)

    def go() -> None:
        while not done.is_set():
            lines = step_lines.get(thread_ts) or loading_messages.get(thread_ts) or config.LOADING_MESSAGES
            if not set_status(channel, thread_ts, config.STATUS, lines):
                return
            done.wait(STATUS_MIN_SECONDS)
            wake.wait(STATUS_REFRESH_SECONDS)
            wake.clear()

    refresher = threading.Thread(target=go, daemon=True)

    def stop() -> None:
        done.set()
        wake.set()
        if refresher.is_alive():
            refresher.join(timeout=10)  # a status set after the reply would linger for 2 minutes
        if status_wake.get(thread_ts) is wake:
            status_wake.pop(thread_ts)
            step_lines.pop(thread_ts, None)

    if config.STATUS:
        status_wake[thread_ts] = wake
        refresher.start()
    return stop


def answer_message(answer: str) -> tuple[str, list | None]:
    """The text and Block Kit blocks to post for an answer. An answer without a card, or with one
    that is not valid, is posted as text alone (with a note on what was wrong with the card)."""
    try:
        text, spec = cards.split(answer)
        if not spec:
            return text, None
        return "\n".join(p for p in (text, cards.summary(spec)) if p), cards.blocks(text, spec)
    except cards.CardError as error:
        log.warning("card left out: %s", error)
        text = cards.CARD_FENCE.sub("", answer.rstrip()).rstrip()
        return f"{text}\n_(card left out: {error})_", None


def footer(model: str) -> str:
    """The line under each answer: the model Claude reports and the configured effort."""
    return f"{model or config.MODEL or 'default model'} · {config.EFFORT} effort"


def post(channel: str, thread_ts: str, text: str, footer: str = "") -> bool:
    """Post an answer, its card as blocks, and the footer under it: small grey text below the blocks,
    an italic last line in the text. Returns whether Slack took it."""
    text, blocks = answer_message(text)
    if footer:
        note = f"\n\n_{footer}_"
        text = text[:39000 - len(note)] + note
        if blocks and len(blocks) < cards.MAX_BLOCKS:
            blocks = blocks + [{"type": "context", "elements": [{"type": "mrkdwn", "text": footer}]}]
    try:
        try:
            app.client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text[:39000], blocks=blocks,
                                        unfurl_links=False)
        except SlackApiError as error:
            if not blocks:
                raise
            log.warning("blocks refused in %s (%s): posting text only", thread_ts, error.response.get("error"))
            app.client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text[:39000], unfurl_links=False)
        return True
    except SlackApiError as error:
        log.error("post in %s failed: %s", thread_ts, error.response.get("error"))
        reply_done(thread_ts)
        return False


def run_session(channel: str, thread_ts: str, requests: list, key: str, resumed: bool,
                on_event=None) -> tuple[str, str]:
    """Hand the thread's new messages to its Claude session; retry once with a new session.
    Returns (answer, model)."""
    for attempt in range(2):
        prompt, last_seen = thread_prompt(channel, thread_ts, requests, key, resumed)
        with lock:
            if thread_ts in busy:
                busy[thread_ts]["seen_until"] = float(last_seen)
        try:
            started = time.time()
            answer, is_error, model = claude_cli.run(key, prompt, on_event)
            claude_cli.update(key, seen_ts=last_seen)
            log.info("session %s answered in %.0fs (error=%s, model=%s)", key, time.time() - started, is_error, model)
            return answer, model
        except RuntimeError as error:
            if attempt:
                raise
            log.warning("session %s failed, retrying with a new one: %s", key, error)


def work(channel: str, thread_ts: str, requests: list) -> None:
    stop_status = show_working(channel, thread_ts)
    live = progress.Progress(app.client, channel, thread_ts, requests[0][1], RELAY_TEAM_ID) if config.STREAM else None
    with lock:
        state = busy.get(thread_ts) or {}
        resumed = state.pop("resumed", False)

    def step_posted(ts: str) -> None:
        with lock:
            state["step_ts"] = ts
            if busy.get(thread_ts) is state:
                save_runs()
    step = progress.StepMessage(app.client, channel, thread_ts, step_emoji, step_posted) if config.STEP_MESSAGE else None
    with lock:
        state["streaming"] = bool(live or step)  # its progress messages must not end the run (see on_message)

    def reply(text: str, ok: bool = True, footer: str = "") -> None:
        stop_status()
        if live:
            live.close(ok)
        with lock:
            state["final"] = True
        posted = post(channel, thread_ts, text, footer)
        if step:
            step.finish()  # after the answer, so the thread never looks empty
            with lock:
                state.pop("step_ts", None)
        if live and ok and posted and not config.KEEP_PROGRESS:
            live.delete()  # the answer is in: the steps that led to it only clutter the thread
        with lock:
            if busy.get(thread_ts) is state:
                state["answered"] = True  # a restart before the reply_done event must not rerun it
                save_runs()
        if config.STATUS:
            set_status(channel, thread_ts, "")  # agent sessions stay "working" after a reply until told otherwise

    key = f"{channel}:{thread_ts}"
    requesters = " ".join(sorted({f"<@{user}>" for _, user in requests}))
    try:
        if not run_slots.acquire(blocking=False):
            log.info("session %s waits: %d runs already working", key, config.MAX_RUNS)
            run_slots.acquire()
        try:
            if live:
                live.start()
            if step:
                step.start()

            def on_event(event: dict) -> None:
                show_step(thread_ts, event)
                if step:
                    step.on_event(event)
                if live:
                    live.on_event(event)
            answer, model = run_session(channel, thread_ts, requests, key, resumed, on_event)
        finally:
            run_slots.release()
        reply(answer or f"{requesters} the Claude session ended without an answer.", footer=footer(model))
    except claude_cli.Stopped:
        with lock:
            who = (busy.get(thread_ts) or {}).get("stopped_by")
        log.info("session %s stopped by %s", key, who)
        reply(f"Stopped by <@{who}>." if who else "Stopped.", ok=False)
    except Exception as error:
        log.error("session %s failed: %s", key, error)
        reply(f"{requesters} the Claude session failed: `{str(error)[:300]}`", ok=False)


def streaming(thread_ts: str) -> bool:
    """The thread's run is streaming its progress and has not posted its answer: claudino's messages
    there are progress, not the answer that ends the run."""
    with lock:
        state = busy.get(thread_ts) or {}
        return bool(state.get("streaming")) and not state.get("final")


def reply_done(thread_ts: str) -> None:
    """claudino replied in the thread: the run is over; start queued requests."""
    with lock:
        state = busy.pop(thread_ts, None)
        if not state:
            return
        save_runs()
        seen_until = state.get("seen_until", state.get("fired_at", 0) + SEEN_WINDOW_SECONDS)
        pending = [(ts, user) for ts, user in state["pending"] if float(ts) > seen_until]
        if len(pending) < len(state["pending"]):
            log.info("dropped %d queued requests the run already saw", len(state["pending"]) - len(pending))
        if not pending:
            return
        state["pending"] = pending
        busy[thread_ts] = {"since": time.time(), "channel": state["channel"], "requests": pending, "pending": []}
        save_runs()
    start(state["channel"], thread_ts, state["pending"])


# A teammate's new message: plain, or with files (Slack marks those file_share). Edits, deletions,
# joins and the like are ignored.
USER_SUBTYPES = {None, "file_share"}


@app.event("message")
def on_message(event: dict) -> None:
    if is_sentry_alert(event):
        hand_over(event["ts"])
        return
    if is_deploy_alert(event):
        hand_over(event["ts"], kind="deploy")
        return
    if is_from_claudino(event):
        if event.get("thread_ts") and event.get("ts") not in progress.STREAM_MESSAGES and not streaming(event["thread_ts"]):
            reply_done(event["thread_ts"])
        return
    if event.get("subtype") not in USER_SUBTYPES or event.get("bot_id") or not event.get("user"):
        return
    if not addressed_to_claudino(event):
        return
    if event["user"] not in config.ALLOWED_USERS:
        log.info("skip %s from %s: not allowed", event.get("ts"), event.get("user"))
        return
    dispatch(event)


@app.event("agent_session_stopped")
def on_session_stopped(event: dict) -> None:
    """Someone clicked stop on the thread's working status: kill the run and drop its queue.
    Slack leaves the status as it is; the run's "Stopped" reply clears it."""
    channel, thread_ts, user = event.get("channel"), event.get("thread_ts"), event.get("user")
    if user not in config.ALLOWED_USERS:
        log.info("ignore stop in %s from %s: not allowed", thread_ts, user)
        return
    with lock:
        state = busy.get(thread_ts)
        running = bool(state) and state["channel"] == channel
        if running:
            state["pending"] = []
            state["stopped_by"] = user
            save_runs()
    if running:
        log.info("stop in %s from %s", thread_ts, user)
        claude_cli.stop(f"{channel}:{thread_ts}")
    elif config.STATUS:
        set_status(channel, thread_ts, "")  # nothing is running: just clear a leftover status


@app.event("reaction_added")
def on_reaction(event: dict) -> None:
    """Acknowledge the event so Bolt does not log it as unhandled."""


def picked(blocks: list, action_id: str, user: str, label: str) -> list:
    """The message's blocks with the clicked button's row replaced by who picked what."""
    note = {"type": "context", "elements": [{"type": "mrkdwn", "text": f"<@{user}> picked *{label}*"}]}
    return [note if b.get("type") == "actions" and any(e.get("action_id") == action_id for e in b.get("elements") or [])
            else b for b in blocks]


@app.action(re.compile(f"^{cards.REPLY_ACTION}_"))
def on_reply_button(ack, body: dict) -> None:
    """A teammate clicked a reply button on a card: send its reply to the thread's session as their request.
    The buttons give way to a note, so nobody sends the same reply twice."""
    ack()
    user, action = body["user"]["id"], body["actions"][0]
    if user not in config.ALLOWED_USERS:
        log.info("ignore button in %s from %s: not allowed", body.get("container", {}).get("message_ts"), user)
        return
    channel, message = body["channel"]["id"], body["message"]
    thread_ts = message.get("thread_ts") or message["ts"]
    label, reply, ts = action["text"]["text"], action["value"], action["action_ts"]
    try:
        app.client.chat_update(channel=channel, ts=message["ts"], text=message.get("text") or label,
                               blocks=picked(message.get("blocks") or [], action["action_id"], user, label))
    except SlackApiError as error:
        log.warning("update after a click in %s failed: %s", thread_ts, error.response.get("error"))
    key = f"{channel}:{thread_ts}"
    seen = float(claude_cli.get(key).get("seen_ts") or 0)
    clicks = [c for c in claude_cli.get(key).get("clicks") or [] if float(c["ts"]) > seen]
    claude_cli.update(key, clicks=clicks + [{"ts": ts, "user": user, "label": label, "reply": reply,
                                             "message_ts": message["ts"]}])
    log.info("button %r in %s from %s", label, thread_ts, user)
    active_threads.add((channel, thread_ts))
    request(channel, thread_ts, ts, user, reply)


@app.action(re.compile(f"^{cards.LINK_ACTION}_"))
def on_link_button(ack) -> None:
    """Slack opens link buttons itself but still sends the click: acknowledge it."""
    ack()


def last_alert() -> float | None:
    """The newest alert handed over; None on the first start. An unreadable file (a full disk once left it
    empty) gives 0, so catching up covers the whole window: alerts already handed over are skipped."""
    try:
        return float(LAST_ALERT_FILE.read_text())
    except FileNotFoundError:
        return None
    except ValueError:
        log.warning("unreadable %s: catching up on the last %ds", LAST_ALERT_FILE, MAX_CATCH_UP_SECONDS)
        return 0.0


def remember(ts: str) -> None:
    last = last_alert()
    if last is None or float(ts) > last:
        try:
            claude_cli.write_atomic(LAST_ALERT_FILE, ts)
        except OSError as error:
            log.error("saving %s failed: %s", LAST_ALERT_FILE, error)


def catch_up() -> None:
    if not config.alerts_enabled():
        return
    last = last_alert()
    if last is None:
        remember(str(time.time()))
        return
    oldest = str(max(last, time.time() - MAX_CATCH_UP_SECONDS))
    try:
        history = app.client.conversations_history(channel=config.ALERT_CHANNEL, oldest=oldest, limit=200)["messages"]
    except SlackApiError as e:  # for example not_in_channel after a reinstall: run without catching up
        log.warning("cannot read missed alerts in %s: %s", config.ALERT_CHANNEL, e.response.get("error"))
        return
    for message in reversed(history):
        if message["ts"] == oldest:
            continue
        if is_sentry_alert(message):
            hand_over(message["ts"])
        elif is_deploy_alert(message):
            hand_over(message["ts"], kind="deploy")


if __name__ == "__main__":
    if not config.ALLOWED_USERS:
        log.warning("CLAUDINO_ALLOWED_USERS is empty: claudino will ignore every message")
    log.info("alerts %s, permission mode %s, Claude runs as %s", "on" if config.alerts_enabled() else "off",
             config.PERMISSION_MODE, config.RUN_AS or "this user")
    threading.Thread(target=prune_files_daily, daemon=True).start()
    catch_up()
    resume_runs()
    SocketModeHandler(app, os.environ["SLACK_APP_TOKEN"]).start()
