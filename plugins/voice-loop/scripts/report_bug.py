#!/usr/bin/env python3
"""voice-loop — the bug-report collector: diagnostics in, a redacted bundle out.

This is `/report-bug`'s whole mechanism; ``scripts/report-bug.sh`` is only a thin launcher, and the
skill (``skills/report-bug/SKILL.md``) is the consent flow around it. Stdlib only, Python 3.10+.

The contract, and every line below serves it:

* **nothing leaves the machine unseen.** ``collect`` writes ONE bundle file and prints the exact
  same bytes to stdout. What the skill shows the user, what lands in the file, and what a transport
  sends are the same string — there is no second, richer copy anywhere.
* **metadata only.** Timestamps, byte counts, chunk counts, rc codes, durations, versions. The words
  someone spoke or heard NEVER leave: every log line is classified by ``LOG_RULES`` and the ones
  whose payload is user speech keep their event and lose their text. A line the table does not know
  is redacted at its first ``": "`` rather than trusted — the safe direction for a table that can
  fall behind the scripts it describes (``tests/test_report_bug.py`` fails the moment it does).
* **no keys, no user, no host.** ``redact`` runs over every string that reaches the bundle — the
  config, the environment, the logs, the health payload, the paths in all of them.
* **the transport never fires by itself.** Each of the three is its own subcommand, invoked only
  after the user has said yes to a named destination.

Why a table of log prefixes rather than a regex for "looks like speech": speech looks like prose,
and so do half the diagnostics. The two scripts that write these logs are in this same directory, so
what each line carries is *known* — an enumerated vocabulary with a drift test beats a heuristic
that has to be right about language it has never seen.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Callable, Sequence

# --- where things are --------------------------------------------------------------------------

# Triage lives where the fixes live. Both other transports are ramps into this one.
REPO = "saharkit/windowsill"

_STATE_DIR = os.path.join(os.environ.get("XDG_STATE_HOME", os.path.expanduser("~/.local/state")), "voice-loop")
_CONFIG_PATH = os.environ.get(
    "VOICE_LOOP_CONFIG",
    os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "voice-loop/config.json"),
)
_PLUGIN_MANIFEST = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".claude-plugin", "plugin.json")

# The state dir, file by file, with what each one is allowed to contribute. `last-spoken` holds the
# text of the previous utterance verbatim, which is exactly what must not travel — it appears here
# for its SIZE and its mtime and nothing else, and that is enforced by there being no code path that
# opens it.
_STATE_FILES = (
    ("dictate.log", "the dictation toggle's log"),
    ("speak.log", "the speaking hook's log"),
    ("spoken.ledger", "the spoken-ledger (opaque line hashes)"),
    ("last-spoken", "the previous utterance — size only, never its text"),
    ("last-spoken-key", "the previous utterance's opaque transcript identity — size only"),
    ("speaking.lock", "the inter-firing speaking lock"),
    ("playing.pid", "the playback pidfile"),
    ("hook-last-fired", "the hook heartbeat stamp"),
    ("dictate.pid", "the recorder pidfile"),
    ("dictate.wav", "the clip being recorded"),
    ("dictate-last.wav", "the last recorded clip"),
    ("dictate-last-toggle", "the key-repeat debounce stamp"),
    ("dictate-stream.pid", "the streaming worker's pidfile"),
    ("contour.json", "the contour poller's status — size only, it names the operator's services"),
    ("contour-announced", "the contour alerts already voiced (opaque alert keys)"),
)

# The one state file whose NAME is not fixed: the streaming worker's result document is
# `dictate-stream.<pid>.json` (windowsill#112 — the pid in the name is what keeps a late worker from
# overwriting a live one's answer). It contributes exactly what `last-spoken` above does — its size
# and its mtime, never a byte of its text, and no code path opens it. The pattern is anchored on the
# digits and FULL-matched, so widening the inventory by one entry cannot pull in a neighbour: not
# `dictate-stream.pid`, not `dictate.log`, nothing but a document dictate.py itself wrote. Every
# match is listed, because a leftover from an earlier worker is precisely what a report about a
# dictation that went missing needs to show.
_STREAM_RESULT_RE = re.compile(r"dictate-stream\.\d+\.json")
_STREAM_RESULT_WHAT = "the streaming session's result — size only, never its text"
# What the row is called when the dir holds none: the absence of this file is itself diagnostic, so
# the inventory says so rather than silently dropping the whole category.
_STREAM_RESULT_ABSENT_NAME = "dictate-stream.<pid>.json"

# How much of each log travels. Sixty lines is two or three full turns of speak.log — enough to see
# a failure and what led to it, small enough that a human reads the whole bundle before consenting.
LOG_TAIL_LINES = 60
JOB_LINES = 20

HEALTH_TIMEOUT = 3.0
GH_TIMEOUT = 30.0

# A pre-filled issue URL has to survive a browser address bar and GitHub's own request line; 8000
# is the usual practical ceiling (8 KiB) with headroom. A mailto: goes through a desktop handler,
# where 2 KiB is the documented Windows limit and the smallest of the three.
ISSUE_URL_LIMIT = 8000
MAILTO_LIMIT = 1800

# The service mailbox for the no-GitHub tier. The address `reports@saharkit.com` (a Google Group)
# receives reports; the `VOICE_LOOP_REPORT_MAILBOX` environment variable overrides it if set. This
# tier composes a mailto: URL in the user's own mail client and sends nothing by itself.
_MAILBOX_ENV = "VOICE_LOOP_REPORT_MAILBOX"
_DEFAULT_MAILBOX = "reports@saharkit.com"


def _default_clock() -> datetime:
    """UTC now. Injected everywhere below so a bundle's stamps are reproducible in a test."""
    return datetime.now(timezone.utc)


Clock = Callable[[], datetime]
Runner = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]


def _default_runner(argv: Sequence[str], timeout: float) -> "subprocess.CompletedProcess[str]":
    """Every subprocess here: an argv LIST (never a shell string), a mandatory wall-clock timeout,
    and check=False so the caller turns an exit code into a result instead of an exception."""
    return subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout, check=False)


# --- redaction ----------------------------------------------------------------------------------

_HOME = os.path.expanduser("~")
_OTHER_HOME_RE = re.compile(r"(/(?:home|Users)/)[^/\s:\"']+")

# --- one host grammar --------------------------------------------------------------------------
#
# A host is spelled the same way whether a scheme precedes it or not, so what a host LOOKS LIKE is
# described once, here, and both passes below are assembled from these fragments. Two hand-rolled
# grammars is how a spelling ends up understood by one pass and not the other (a portless
# `[fd00::1234]`), and how one pass keeps a loopback the other redacts. There is one grammar now,
# and one loopback predicate (`_is_loopback`) that every site calls.

# An IPv6 literal, anchored on the two spellings that cannot be anything else: a `::` elision, or
# the full eight groups. Nothing looser is safe, because this grammar also runs over log PROSE,
# where `05:17:33` is a clock and `[INFO]` is a level. The last character must be hex or a colon so
# a sentence's full stop is not swallowed; `.` is in the class for the IPv4-mapped form
# (`::ffff:10.0.0.1`). Every quantifier is BOUNDED at the literal's 45-character maximum, so a log
# line that is one long hex blob costs a fixed amount of work per position rather than a quadratic
# scan of the rest of the line.
_IPV6 = (
    r"(?=[0-9A-Fa-f:.]{0,45}::"
    r"|(?:[0-9A-Fa-f]{1,4}:){7}[0-9A-Fa-f]{1,4}(?![0-9A-Fa-f])"
    # the full eight-group form carrying an IPv4 tail (`0:0:0:0:0:ffff:10.0.0.1`): six hex groups
    # then a dotted quad. The compressed `::ffff:10.0.0.1` form is already covered by the `::`
    # branch above; this is the NON-compressed full form, whose hex prefix used to leak past the
    # IPv4 rule below (the quad was redacted, the six groups in front of it were not).
    r"|(?:[0-9A-Fa-f]{1,4}:){6}(?:\d{1,3}\.){3}\d{1,3}(?![0-9.])"
    r")"
    r"[0-9A-Fa-f:.]{1,44}[0-9A-Fa-f:]"
)
# A zone id names an INTERFACE, not a network, and Linux lets an interface be called nearly
# anything — `eth0`, `eth0.100`, `br_lan`, `wlp3s0-ap`. Inside brackets it is therefore any run up
# to the closing bracket; bare in prose it is bounded to the interface-name charset so it cannot
# swallow the words after the address.
_ZONE_IN_BRACKETS = r"(?:%[^\]\s]+)?"
_ZONE_BARE = r"(?:%[A-Za-z0-9._-]+)?"

_HOST_BRACKETED_IPV6 = rf"\[{_IPV6}{_ZONE_IN_BRACKETS}\]"
# The lookbehind keeps a bare IPv6 from starting mid-token, but it must leave room for the
# `label:address` spelling a reason string carries (`default route via gateway:fd00::1234`). A colon
# immediately before the literal is therefore allowed UNLESS it is itself preceded by a hex digit:
# `letter:` is a label delimiter and passes, `digit:` is the tail of a longer address and does not.
# (`.`/`-`/`%` stay excluded — an IPv6 abutting one of those is not a spelling real prose carries,
# and allowing it would reach for false matches that cost more than the rare true one.)
_HOST_BARE_IPV6 = rf"(?<![0-9A-Za-z._%\-])(?<![0-9A-Fa-f]:){_IPV6}{_ZONE_BARE}"
# A NAME is recognisable as a host only by its shape: dotted labels ending in a TLD-ish label of
# two or more letters, OR a single label in the known set below. That set stays deliberately small
# — every `word:digits` pattern it catches also matches `code:1006`, `pid:4321` and `task:42` if it
# grows too broad, and a close code missing from a bug report costs more than a dotless service name
# kept. The loopback names are derived from `_LOOPBACK_HOSTS` below, so a name added there
# automatically appears here.
# The DOTTED shape below carries the labels themselves: they are unicode (`\w` is unicode for a str
# pattern), so a host typed in its native script (`café.example.com`, `тест.рф`) is a host on the
# same terms as its ASCII punycode form and neither spelling leaks. The last label is letters-only —
# `[^\W\d_-]` is a word char that is not a digit, underscore or hyphen — matching a TLD of two or
# more letters in any script (and still excluding `dictate.debounce_ms`).
_HOST_DOTTED_NAME = r"(?:[\w-]+\.)+[^\W\d_-]{2,24}"
# Credentials ride in front of a host as `user:pass@`; they leave with the host they name. Bounded
# like everything else here: this fragment sits in front of every alternative, so an unbounded run
# would rescan the rest of the line from every position of a long token.
_USERINFO = r"(?:[^\s/@\"'<>]{1,128}@)?"
# One port grammar for every alternative in both passes.
_PORT = r"\d{1,5}(?!\d)"

# The ONE loopback set. Every spelling lives here and nowhere else — `_is_loopback` normalises
# before asking, so brackets, a zone id and letter case are not separate entries.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0:0:0:0:0:0:0:1", "0.0.0.0"})

# Single-label hostnames from the loopback set — name-shaped entries (no dots, colons, or digits)
# that must appear in the bare-host regex so the regex and the loopback set stay in agreement.
# Currently only "localhost"; all other loopback entries are IP addresses matched by other rules.
_LOOPBACK_NAMES = frozenset(
    {h for h in _LOOPBACK_HOSTS if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", h)}
)

# Single-label hostnames known to be LAN service names in diagnostic prose. Each one here also
# matches `word:digits` — the shape of `code:1006`, `pid:4321` and every other label:number
# token in the logs — so the set stays deliberately small. A name here is redacted like any
# other non-loopback host.
_KNOWN_SINGLE_LABEL_HOSTS: frozenset[str] = frozenset({"voicebox"})

# The named-host alternatives in the bare-host regex: loopback names (so a name added to
# `_LOOPBACK_HOSTS` is recognised as a host automatically) plus known single-label service
# names. Sorted longest-first so the regex engine tries the longest match first.
_NAMED_HOSTS = tuple(sorted(_LOOPBACK_NAMES | _KNOWN_SINGLE_LABEL_HOSTS, key=len, reverse=True))
_NAMED_HOSTS_RE = "|".join(re.escape(h) for h in _NAMED_HOSTS)

# The scheme'd form. The port is optional (`https://api.example.com/v1` has none) and so is the
# userinfo. After a scheme, ANY run up to the path is a host — a name needs no dot to be one there,
# and bracket content the IPv6 grammar does not recognise is redacted by the catch-all rather than
# left standing. The scheme itself is not sensitive, so it is ANY scheme in ANY case (RFC 3986's
# `ALPHA *( ALPHA / DIGIT / "+" / "-" / "." )`): a report that catches `https://` but lets `ftp://`,
# `ssh://`, `postgres://` or an uppercase `HTTP://` through has kept the host AND its inline
# credentials and lost nothing of diagnostic value.
_URL_RE = re.compile(
    rf"\b(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://)(?P<userinfo>{_USERINFO})"
    rf"(?P<host>{_HOST_BRACKETED_IPV6}|[^\s/:\"'<>)\]]+)"
    rf"(?::(?P<port>{_PORT}))?"
)
# The same host, bare in prose: "Connection refused to deepgram.corp.internal:443", "TLS failed for
# [fd00::1234]:8443", "bound to fe80::1%eth0". Two families, because they are not equally
# recognisable:
#   * an IP LITERAL is a host on sight, so the port is optional — a portless `[fd00::1234]` names
#     the user's network exactly as precisely as one with a port;
#   * a NAME is a host only because a port follows it, so the port is required. Without that,
#     `dictate.debounce_ms`, `config.json` and every other dotted token in the logs would be read
#     as a host and destroyed.
# A dotted quad is handled by `_IPV4_RE` below rather than by a fourth alternative here: it needs
# rewriting with or without a port, which is exactly what that rule already does.
_BARE_HOST_PORT_RE = re.compile(
    rf"(?P<ipuser>{_USERINFO})(?P<ip>{_HOST_BRACKETED_IPV6}|{_HOST_BARE_IPV6})"
    rf"(?::(?P<ipport>{_PORT}))?"
    rf"|(?P<nameuser>{_USERINFO})\b(?P<name>{_HOST_DOTTED_NAME}"
    + (f"|{_NAMED_HOSTS_RE}" if _NAMED_HOSTS_RE else "") +
    rf")\.?\s*:\s*(?P<nameport>{_PORT})"
)
# `\.?\s*:\s*` (not a bare `:`) so a name still reads as a host when its port is spelled other than
# `:port`: with a DNS root dot (`deepgram.corp.internal.:443` — `host.` is a fully-qualified name)
# or with stray whitespace around the colon (`deepgram.corp.internal :443`). The `name` group holds
# neither the dot nor the whitespace, so a redacted endpoint comes out clean as `<host>:port`.
# An address also reaches the logs bare, with no scheme in front of it: "Connection refused to
# 192.168.7.31" is a urllib reason string, and it names the user's network just as precisely as a
# URL does. A dotted quad is unambiguous enough to rewrite on sight, port or no port (a version
# number has three components, not four); a bare *hostname* in prose is not, and is left to the two
# rules above.
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")

# `session.py:117` and `File app.py:42` are source locations and `spoken.ledger:3` is a state file
# — a bug report exists to carry them, and the host grammar above cannot tell them from
# `voicebox.lan:8355` on shape alone. The trade is deliberate and it runs one way: a host whose
# last label is a source-file suffix is kept. Some of these are also real TLDs (`.py` is Paraguay),
# so an endpoint spelled like a filename survives redaction — the diagnostics are worth it.
_FILE_SUFFIXES = frozenset({
    "bak", "bash", "bz2", "c", "cc", "cfg", "conf", "cpp", "crt", "css", "csv", "db", "err", "flac",
    "gif", "gz", "h", "hpp", "html", "ini", "jpeg", "jpg", "js", "json", "key", "kt", "ledger",
    "lock", "log", "lua", "m4a", "md", "mjs", "mp3", "ogg", "out", "pdf", "pem", "php", "pid",
    "png", "py", "pyc", "pyi", "rb", "rs", "rst", "sh", "sock", "sql", "sqlite", "svg", "swift",
    "tar", "tmp", "toml", "ts", "tsv", "txt", "wav", "xml", "xz", "yaml", "yml", "zip",
})

# Ordered: the shaped credentials first (so a token is named as one), the catch-all long run last.
# The catch-all is deliberately blunt — anything 32 characters of key-alphabet long is either a
# secret or a hash, and neither is worth a diagnosis.
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}"), "<redacted-key>"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}"), "<redacted-key>"),
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}"), "<redacted-key>"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}"), "<redacted-key>"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]*"), "<redacted-key>"),
    (re.compile(r"(?i)\b(bearer|authorization|api[_\-]?key|token|secret|password)\b([\"'\s:=]+)[^\s\"']+"), r"\1\2<redacted-key>"),
    (re.compile(r"\b[A-Za-z0-9_\-]{32,}\b"), "<redacted-key>"),
)

_SECRET_KEY_RE = re.compile(r"(?i)(key|token|secret|password|auth|credential)")


def usernames() -> tuple[str, ...]:
    """Every name this machine calls its user, longest first so the longest match wins.

    Short names are skipped: replacing a two-letter login everywhere would mangle the diagnostics it
    is meant to protect, and a two-letter login is not what identifies anybody.
    """
    names = {os.path.basename(_HOME)}
    for var in ("USER", "LOGNAME", "USERNAME"):
        names.add(os.environ.get(var, ""))
    try:
        names.add(getpass.getuser())
    except Exception:  # no passwd entry and no env var: nothing to redact, not a failure
        pass
    return tuple(sorted((name for name in names if len(name) >= 3), key=len, reverse=True))


def _is_loopback(host: str) -> bool:
    """The one loopback question, asked the one way, by every rule in this section.

    Normalised before it is asked: brackets are punctuation around an IPv6 literal, a zone id names
    the interface rather than the network, and case is not a fact — so `[::1]`, `::1%lo` and `::1`
    are one answer. Loopback is the fact a bug report most wants to keep: it names nobody, and "the
    server was not listening on this machine" is the diagnosis half these reports need.
    """
    return host.strip("[]").split("%", 1)[0].lower() in _LOOPBACK_HOSTS


def _looks_like_a_file(host: str) -> bool:
    """True for `session.py`, `config.json`, `spoken.ledger` — a path, not an endpoint.

    A source location is ONE label before a file suffix (`app.py:42`, `session.py:117`). A token
    with two or more labels before a suffix that is ALSO a TLD (`api.evil.py:443`,
    `relay.corp.sh:443`) is a subdomained host, not a file, and is redacted. The single-label form
    (`evil.py:443`) stays ambiguous — it is shape-identical to `app.py:42`, and no shape rule can
    tell them apart — and is kept, because losing a stray single-label host costs less than eating a
    real source location (`.py`/`.sh`/`.md` hostnames are exotic; `app.py:42` is every traceback).
    """
    labels = host.split(".")
    return len(labels) == 2 and labels[-1].lower() in _FILE_SUFFIXES


def _redact_host(match: "re.Match[str]") -> str:
    """A scheme'd URL with its host gone: `http://voicebox.lan:8355/tts` -> `http://<host>:8355/tts`.

    The scheme, the port and the path stay — they are the diagnosis. Inline credentials
    (`user:pass@`) leave with the host.
    """
    host, port = match.group("host"), match.group("port")
    lead = "<user>@" if match.group("userinfo") else ""
    shown = host if _is_loopback(host) else "<host>"
    return f"{match.group('scheme')}{lead}{shown}" + (f":{port}" if port else "")


def _redact_bare_host_port(match: "re.Match[str]") -> str:
    """The same host with no scheme in front of it, as urllib's reason strings spell it.

    Either the IP-literal alternative matched (port optional) or the dotted-name one did (port
    required); the two groups are read the same way and answered by the same predicate.
    """
    if match.group("ip") is not None:
        host, port, userinfo = match.group("ip"), match.group("ipport"), match.group("ipuser")
    else:
        host, port, userinfo = match.group("name"), match.group("nameport"), match.group("nameuser")
        if _looks_like_a_file(host):
            return match.group(0)  # a traceback location is the report's whole diagnostic value
    lead = "<user>@" if userinfo else ""
    shown = host if _is_loopback(host) else "<host>"
    return f"{lead}{shown}:{port}" if port else f"{lead}{shown}"


def redact(text: str) -> str:
    """Every string that reaches the bundle goes through here.

    Order matters: the home directory collapses to ``~`` before usernames are hunted (so the common
    case is one clean substitution), other users' homes next, then bare logins as whole words, then
    hosts, then credentials — the credential sweep runs last so it also catches whatever the earlier
    rewrites left behind.
    """
    if not text:
        return text
    if _HOME and _HOME != "/":
        text = text.replace(_HOME, "~")
    text = _OTHER_HOME_RE.sub(r"\1<user>", text)
    for name in usernames():
        text = re.sub(rf"\b{re.escape(name)}\b", "<user>", text)
    text = _URL_RE.sub(_redact_host, text)
    # Then the same hosts bare in prose ("Connection refused to deepgram.corp.internal:443"), and
    # last the dotted quad, which needs no port to be an address.
    text = _BARE_HOST_PORT_RE.sub(_redact_bare_host_port, text)
    text = _IPV4_RE.sub(lambda m: m.group(0) if _is_loopback(m.group(0)) else "<host>", text)
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def redact_value(node: object, key: str = "") -> object:
    """A config/health tree with its secrets gone and its strings redacted.

    A key whose NAME says credential loses its value outright — the useful fact is that it is set,
    not what it is. ``*_env`` is the exception the config schema depends on: it names an environment
    variable rather than holding a secret, and a report that hides which variable was consulted
    hides the actual bug ("the key file is unset and $VOICE_LOOP_TTS_API_KEY is empty").
    """
    if isinstance(node, dict):
        return {str(k): redact_value(v, str(k)) for k, v in node.items()}
    if isinstance(node, list):
        return [redact_value(v, key) for v in node]
    if isinstance(node, str):
        if key and not key.endswith("_env") and not key.endswith("_file") and _SECRET_KEY_RE.search(key):
            return "<redacted-key>" if node else ""
        return redact(node)
    return node


# --- the log vocabulary ---------------------------------------------------------------------------

# Every line speak.py and dictate.py write, and what may travel from it.
#
#   (prefix, cut_at)
#     prefix  — the literal head of the log call's format string, up to its first interpolation.
#               This is the row's id: the drift test in tests/test_report_bug.py reads both scripts
#               and fails if any log call's head is not one of these.
#     cut_at  — None when the whole message is metadata. Otherwise the delimiter at which the
#               message stops being metadata: everything from the FIRST occurrence of it onward is
#               replaced by a character count. Those are the eight lines that carry user speech, a
#               server's echo of it, or a config value repr — the payloads a bug report must not have.
LOG_RULES: tuple[tuple[str, str | None], ...] = (
    # speak.py
    ("config ignored (", None),
    # the credential-closure change (#5816): the OBSOLETE_KEYS table in
    # speak.py / dictate.py names the deleted key_file / api_key_env settings
    # so a config that still carries them is warned about. The names never
    # appear in argv or the log; the line is configuration metadata only.
    ("config ignored: ", None),
    ("marker with no text", None),
    ("ledger unwritable: ", None),
    ("ledger trim failed: ", None),
    ("synthesis unreachable: ", None),
    ("stream chunk ", None),
    ("stream error after ", "chunk(s): "),
    ("stream read failed after ", None),
    ("stream refused (", "): "),
    ("stream unreachable: ", None),
    ("empty synthesis from ", None),
    ("synthesis returned an error document: ", "document: "),
    ("stop: still playing after ", None),
    ("stop: hook deadline reached while waiting for playback", None),
    ("stop: hook deadline reached while waiting for transcript", None),
    ("stop: the line waited ", None),
    ("stop: the line in front finished after ", None),
    # the flush-race extension (#106): three verdicts about the transcript FILE — sizes and
    # elapsed seconds, never a word of what was in it
    ("stop: the transcript stopped growing after ", None),
    ("stop: the transcript is still growing after ", None),
    ("stop: the transcript was still being written", None),
    ("player failed: ", None),
    # Recording deferral: hold timing and terminal source errors are metadata only.
    ("recording live — waiting to speak (", None),
    ("recording still live after ", None),
    ("hold: hook deadline reached while a recording was live — dropping held utterance", None),
    ("audio source failed: ", None),
    ("hook payload was not JSON", None),
    ("no transcript to read: transcript_path=", None),
    ("eager: another firing is speaking", None),
    ("stop: the speaking lock is still held", None),
    ("seeded ", None),
    ("stop: nothing new", None),
    ("stop: gave up with nothing new", None),
    ("stop: waiting because extract was ", None),
    ("stop: exited with no reason recorded", None),
    # the two quiet exits #106 made audible: neither carries a word of the turn's text
    ("stop: nothing marked in the last assistant message", None),
    ("stop: speech is switched off", None),
    ("speaking lock is unsupported on this platform — proceeding unlocked", None),
    # the lockfile's own path is state-dir metadata, not user speech
    ("the lockfile ", None),
    ("stop: dropped a read identical to the last spoken line (dedup): ", "(dedup): "),
    ("text: ", "text: "),
    ("local command failed: ", None),
    ("local command unparseable: ", None),
    ("local command is empty", None),
    ("local command rc=", None),
    ("timings extract_ms=", None),
    ("cloud tts: no key (set the tts_api_key plugin option in /config)", None),
    # a builder refusing a misconfiguration (an unset ElevenLabs voice) — the reason is fixed prose
    ("cloud tts misconfigured: ", None),
    # a failed cloud request whose resolved endpoint was a local address (windowsill#270). The
    # only host the line can ever name is loopback, which the bundle already redacts whole, so no
    # cut: the whole message is metadata.
    ("cloud tts: the endpoint resolved to a local address (", None),
    # a provider name the registry does not know is the user's own typo — cut like paste_target's
    ("tts.cloud.provider is not a known provider — using ", "instead of "),
    ("stream died before its first chunk", None),
    # the resident ElevenLabs streaming holder (windowsill#113): lifecycle and degrade lines. None
    # carries a word of the turn's text (that travels over the holder's socket, not the log); the
    # {err} is a WebSocketError/TtsStreamClosed reason — host/status at most, never the key (the
    # websocket client's refusals are status-only by construction).
    ("cloud stream degraded before the first chunk", None),
    ("cloud stream: could not reach the holder", None),
    ("stream holder priming failed", None),
    ("stream holder did not start", None),
    ("stream holder did not bind its socket in time", None),
    ("stream holder could not bind its socket", None),
    ("stream holder idle — exiting", None),
    ("stream holder: a line failed after", None),
    # the credential-closure change (#5816): the speak holder's "no key" line
    # now names the userConfig option in /config, not a key file. The phrase
    # carries no key, only the operator's path to one.
    ("stream holder: no key (set the tts_api_key plugin option", None),
    ("played rc=", None),
    ("nothing played via=", None),
    # the contour check (#40): the count is metadata, but the alert text names the operator's
    # services — host:port derived from THEIR config's URLs — so the message itself is cut
    ("contour: another firing is speaking", None),
    ("contour: the page reached no player", None),
    ("contour: already announced", None),
    ("contour: voicing ", "alert(s): "),
    # dictate.py
    ("dictate.debounce_ms is not a usable number (", "number ("),
    ("stt unreachable: ", None),
    ("stt request rejected: ", None),
    ("stt response rejected: ", None),
    ("stt command rejected: ", None),
    ("stt command returned ", None),
    ("stt command failed: ", None),
    # the provider name and the env var names it tried; both are config-shaped metadata, and
    # naming which provider had no key is the whole diagnostic value of the line
    ("stt.cloud.provider is not a known provider — using ", "instead of "),
    ("cloud stt failed — falling back to local whisper", None),
    # the relay socket-lifecycle messages (windowsill#5870, R5). The lines
    # carry only the OS error class name and fixed prose — no host, no path,
    # no key. They live here so the bundle reads the relay's misbehaviour
    # without revealing where it is bound.
    ("cloud stt: relay socket not safe (", None),
    ("cloud stt: relay connect refused (", None),
    ("cloud stt: relay write failed (", None),
    ("cloud stt: relay silent past deadline (", None),
    # the credential-closure change (#5816): the relay holds the key and the script
    # never sees the words, so the line carries a character count in the plugin's
    # existing speech-redaction form (windowsill#5870, R7) rather than the transcript.
    # Cut at "relay: " — the redaction form is the same ``<redacted N chars>`` shape
    # the rest of the speech-shaped log lines use, and the line is no different in
    # what it reveals (the length is metadata; the sentence is the user's).
    ("cloud stt via relay: ", "relay: "),
    # streaming dictation (#99): the worker's lifecycle and the degrade. Counts, byte totals, pids
    # and socket reasons — the transcript itself travels only through the `transcript: ` row above,
    # which is cut, and the `stream result` file is listed for its size and never opened.
    ("stt.cloud.streaming is on but ", None),
    # fix(#5881) — streaming opt-in on a platform without AF_UNIX (Windows without AF_UNIX in
    # the stdlib build): the worker logs the platform line and takes the batch path. The line
    # is fixed prose — a contract, not a payload.
    ("stt.cloud.streaming: AF_UNIX unavailable on this platform", None),
    ("stream worker started pid=", None),
    ("stream worker did not start: ", None),
    ("stream worker did not finish within ", None),
    ("stream worker pid not recorded: ", None),
    ("stream result not written: ", None),
    ("paste lock not written: ", None),
    ("streaming stt done: finals=", None),
    ("streaming stt failed (", None),
    ("streaming stt heard nothing back from the server", None),
    ("dictation latency stop_to_paste_ms=", None),
    # the plaintext endpoint warnings (#110) are gone with the warnings themselves (#215): a
    # clear-text endpoint carrying a credential is now REFUSED at configuration time, and that
    # refusal line is built dynamically — so it travels the unknown-line path, cut at its first
    # ": " with the hostname dropped, and is counted as unclassified in the bundle.
    ("debounce stamp unavailable (", None),
    ("debounce stamp locked by another toggle", None),
    ("debounce stamp not written: ", None),
    ("pidfile claim failed: ", None),
    ("no recorder available", None),
    ("recorder failed: ", None),
    ("recording via ", None),
    ("recording rejected: ", None),
    ("stream result rejected: ", None),
    ("recorder pid ", None),
    # Windows native dictation (windowsill#177): the dshow recorder line carries the DirectShow
    # device name — routinely a person's name, a phone model or a company name — so the name is
    # cut at " device=". The pid stays: it is metadata, and it sits BEFORE the device so the cut
    # drops the name and nothing else.
    ("ffmpeg -f dshow recording pid=", " device="),
    # Windows native dictation (windowsill#177): the dshow discovery call did not name a capture
    # device. Same redaction shape as "no recorder available" — the line names the failure and
    # nothing else.
    ("dshow discovery returned no device", None),
    ("clip too short (", None),
    ("transcript: ", "transcript: "),
    ("empty transcription", None),
    ("no clipboard tool (", None),
    ("clipboard failed: ", None),
    # the resolved-tier name (#179, defect 3): tells the operator which tier was picked — the
    # line is a tier name, NOT a payload, so no redaction
    ("clipboard resolved: ", None),
    ("auto-pasted (", None),
    ("auto-paste unavailable", None),
    ("toggle ignored — key repeat (", None),
    ("toggle ignored — previous dictation still finishing (transcription/paste in progress)", None),
    ("pidfile already claimed", None),
    # the belt-and-suspenders echo guard (windowsill#101): the transcript is dropped, so the log
    # states the fact and the dropped character count — the text itself is never written
    ("echo guard: transcript matches the last spoken line — dropped", None),
    ("dictate.paste_target is not a known value (", ") — using"),
    ("focus probe failed (", None),
    ("focus probe returned ", " — focus"),
    ("focus not recorded: ", None),
    ("focus at start: ", " — the same-window"),
    ("focus moved since this recording started", None),
    ("accessibility permission denied", None),
    ("auto-paste denied", None),
    ("paste spawn failed (", None),
    # both
    ("unexpected error: ", "unexpected error: "),
)


def _validate_log_rules() -> None:
    """Run at import: an ambiguous table would silently classify a line under the wrong row."""
    seen: set[str] = set()
    for prefix, cut_at in LOG_RULES:
        if not prefix:
            raise ValueError("LOG_RULES: an empty prefix matches every line")
        if prefix in seen:
            raise ValueError(f"LOG_RULES: duplicate prefix {prefix!r}")
        if cut_at is not None and not cut_at:
            raise ValueError(f"LOG_RULES: {prefix!r} has an empty cut marker")
        seen.add(prefix)
    for prefix in seen:
        for other in seen:
            if prefix != other and other.startswith(prefix):
                raise ValueError(f"LOG_RULES: {prefix!r} also matches {other!r} — one line, two rows")


_validate_log_rules()

# The scrubbed lines that read as "a piece of work finished, and how it went". The bundle lists the
# last JOB_LINES of them separately, because a maintainer's first question is always "did the last
# few actually complete, and how long did they take".
_JOB_PREFIXES = (
    "dictation latency stop_to_paste_ms=",
    "streaming stt done: finals=",
    "played rc=",
    "nothing played via=",
    "timings extract_ms=",
    "transcript: ",
    "clip too short (",
    "empty transcription",
    "recording via ",
    "local command rc=",
)

_TIMESTAMP_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}) (.*)$")

_MATCH_ORDER = tuple(sorted(LOG_RULES, key=lambda row: len(row[0]), reverse=True))


def scrub_message(message: str) -> tuple[str, bool]:
    """One log message, reduced to what may travel. Returns ``(scrubbed, classified)``.

    A message the table does not recognise is NOT trusted: it is cut at its first ``": "`` the same
    way a known content-bearing line would be — and if it has no such delimiter, it travels as its
    size alone. Either way it is reported as unclassified, so the bundle says out loud that this
    machine's scripts have moved on from this table.
    """
    for prefix, cut_at in _MATCH_ORDER:
        if message.startswith(prefix):
            if cut_at is None:
                return redact(message), True
            return _cut(message, prefix, cut_at), True
    return _cut(message, "", ": "), False


def _cut(message: str, prefix: str, cut_at: str) -> str:
    """Keep the message up to and including ``cut_at``; replace the rest with its size.

    The count is the point: "the transcript was 41 characters" is a real diagnostic (it separates
    "STT returned nothing" from "STT returned something the paste dropped") and it is not the words.
    """
    index = message.find(cut_at)
    if index < 0:
        head, tail = prefix, message[len(prefix):]
    else:
        head, tail = message[: index + len(cut_at)], message[index + len(cut_at):]
    if not tail:
        return redact(head)
    return f"{redact(head)}<redacted {len(tail)} chars>"


def scrub_log_line(line: str) -> tuple[str, bool]:
    """One raw log line -> what may travel, and whether the table recognised it.

    A line without the scripts' timestamp is not one of their log calls at all: it is a subprocess's
    stderr, appended straight to the same file (the recorder, the player, the clipboard tool, a
    whisper.cpp ``stt.command`` — which prints its transcript there). Third-party output is
    unclassifiable by construction, so it travels as its size alone.
    """
    if not line.strip():
        return "", True  # a blank line separates a tool's output; it carries nothing to withhold
    match = _TIMESTAMP_RE.match(line)
    if not match:
        return f"<tool output, {len(line)} chars, withheld>", True
    stamp, message = match.group(1), match.group(2)
    scrubbed, classified = scrub_message(message)
    return f"{stamp} {scrubbed}", classified


def read_log_tail(path: str, lines: int = LOG_TAIL_LINES) -> dict[str, object]:
    """The last ``lines`` of a log, scrubbed, with a verified read status.

    Content is recovered with replacement characters so one damaged byte cannot hide the
    useful tail.  A separate strict probe records whether the source was fully decodable.
    """
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            raw = fh.read().splitlines()
    except FileNotFoundError:
        return {"present": False, "status": "missing", "lines": [], "unclassified": 0}
    except OSError as err:
        return {"present": False, "status": "unreadable", "read_detail": type(err).__name__, "lines": [], "unclassified": 0}

    status = "ok"
    detail = ""
    try:
        with open(path, encoding="utf-8") as fh:
            fh.read()
    except UnicodeDecodeError as err:
        status = "malformed"
        detail = f"{type(err).__name__}: {err}"
    except FileNotFoundError:
        status = "missing"
        detail = f"{path} disappeared after reading"
    except OSError as err:
        status = "unreadable"
        detail = f"{type(err).__name__}: {err}"

    tail = raw[-lines:] if lines > 0 else []
    scrubbed, unclassified = [], 0
    for line in tail:
        text, classified = scrub_log_line(line)
        scrubbed.append(text)
        unclassified += 0 if classified else 1
    result: dict[str, object] = {
        "present": True,
        "status": status,
        "total_lines": len(raw),
        "lines": scrubbed,
        "unclassified": unclassified,
    }
    if detail:
        result["read_detail"] = detail
    return result


def recent_jobs(*tails: dict[str, object], limit: int = JOB_LINES) -> list[str]:
    """The last few outcome lines across the logs, newest last — already scrubbed by the tails."""
    picked: list[str] = []
    for tail in tails:
        for line in tail.get("lines", []):  # type: ignore[union-attr]
            message = line.split(" ", 1)[-1]
            if message.startswith(_JOB_PREFIXES):
                picked.append(line)
    return picked[-limit:]


# --- collection -----------------------------------------------------------------------------------


def read_json(path: str) -> tuple[dict, str]:
    """A JSON file as a dict, with missing, unreadable and malformed kept distinct."""
    try:
        with open(path, encoding="utf-8") as fh:
            loaded = json.load(fh)
    except FileNotFoundError:
        return {}, "absent"
    except OSError as err:
        return {}, f"unreadable ({type(err).__name__})"
    except (ValueError, UnicodeDecodeError) as err:
        return {}, f"malformed ({type(err).__name__})"
    return (loaded, "ok") if isinstance(loaded, dict) else ({}, f"malformed (expected object, got {type(loaded).__name__})")


def collect_versions() -> dict[str, object]:
    manifest, note = read_json(_PLUGIN_MANIFEST)
    return {
        "plugin": manifest.get("version", "unknown"),
        "plugin_manifest": note,
        "python": platform.python_version(),
    }


def collect_machine() -> dict[str, object]:
    """OS and hardware CLASS — what a maintainer needs to reproduce, nothing that names a machine.

    Deliberately absent: the hostname, the kernel build string and the release, each of which is
    either identifying or a version of "which laptop is this".
    """
    return {
        "system": platform.system(),
        "arch": platform.machine(),
        "cpus": os.cpu_count(),
        "session_type": os.environ.get("XDG_SESSION_TYPE", ""),
        "desktop": os.environ.get("XDG_CURRENT_DESKTOP", ""),
        "locale": os.environ.get("LANG", ""),
    }


def collect_environment() -> dict[str, str]:
    """The plugin's own environment variables, except those that carry a credential.

    The credential-closure change (#5816) removed the named env-var reads from
    ``speak.py`` / ``dictate.py`` and the voice-loop MCP server holds the userConfig
    keys. A credential-named ``VOICE_LOOP_*`` variable is therefore skipped entirely
    from the bundle — not reported as ``<set>``, not redacted. The plugin no longer
    documents a credential-shaped variable for the installer to set.
    """
    found = {}
    for name in sorted(os.environ):
        if not name.startswith("VOICE_LOOP_"):
            continue
        if _SECRET_KEY_RE.search(name):
            continue
        found[name] = redact(os.environ[name])
    return found


def collect_config(path: str = _CONFIG_PATH) -> tuple[dict[str, object], dict]:
    """The config section of the bundle, plus the RAW config the caller still needs (the endpoints
    to probe live in it). Read once: a report should not race a user editing their own config."""
    config, note = read_json(path)
    return {"path": redact(path), "status": note, "config": redact_value(config)}, config


def collect_tools() -> dict[str, bool]:
    """Which pieces of the contour are installed at all — the answer to half the reports."""
    return {name: shutil.which(name) is not None for name in (
        "python3", "gh", "jq", "aplay", "paplay", "afplay", "ffmpeg", "pw-record", "arecord",
        "sox", "wl-copy", "xclip", "pbcopy", "wtype", "xdotool", "ydotool", "say",
    )}


def fetch_health(endpoint: str, timeout: float = HEALTH_TIMEOUT) -> dict[str, object]:
    """GET ``<endpoint>/health``. Unreachable is the most common bug report there is, so the failure
    is a reported value rather than an exception. Proxies bypassed, parity with the other scripts."""
    if not endpoint:
        return {"endpoint": "", "reachable": False, "error": "no endpoint configured"}
    url = f"{endpoint.rstrip('/')}/health"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(urllib.request.Request(url, method="GET"), timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as err:
        return {"endpoint": redact(url), "reachable": True, "error": f"HTTP {err.code}"}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as err:
        return {"endpoint": redact(url), "reachable": False, "error": f"{type(err).__name__}"}
    return {
        "endpoint": redact(url),
        "reachable": True,
        "health": redact_value(payload) if isinstance(payload, dict) else {},
    }


def endpoints(config: dict) -> list[str]:
    """The distinct endpoints the config points at, in config order."""
    found: list[str] = []
    for section in ("stt", "tts"):
        node = config.get(section)
        endpoint = node.get("endpoint", "") if isinstance(node, dict) else ""
        if isinstance(endpoint, str) and endpoint and endpoint not in found:
            found.append(endpoint)
    return found


def _state_inventory(state_dir: str) -> tuple[tuple[str, str], ...]:
    """The exact names, then whatever per-worker stream results this dir actually holds.

    Nothing is inventoried that is not named here or matched by `_STREAM_RESULT_RE` — reading the
    dir listing is how the pid-carrying name is FOUND, never a licence to report what it finds."""
    try:
        found = sorted(name for name in os.listdir(state_dir) if _STREAM_RESULT_RE.fullmatch(name))
    except OSError:
        found = []
    names = found or [_STREAM_RESULT_ABSENT_NAME]
    return (*_STATE_FILES, *((name, _STREAM_RESULT_WHAT) for name in names))


def collect_state(state_dir: str = _STATE_DIR, clock: Clock = _default_clock) -> list[dict[str, object]]:
    """Size and age of each state file. Never a byte of any of their contents."""
    now = clock()
    rows = []
    for name, what in _state_inventory(state_dir):
        path = os.path.join(state_dir, name)
        try:
            stat = os.stat(path)
        except OSError:
            rows.append({"name": name, "what": what, "present": False})
            continue
        age = now - datetime.fromtimestamp(stat.st_mtime, timezone.utc)
        rows.append({
            "name": name,
            "what": what,
            "present": True,
            "bytes": stat.st_size,
            "age_seconds": round(age.total_seconds(), 1),
        })
    return rows


def build_bundle(
    *,
    summary: str = "",
    state_dir: str = _STATE_DIR,
    config_path: str = _CONFIG_PATH,
    lines: int = LOG_TAIL_LINES,
    clock: Clock = _default_clock,
    health_timeout: float = HEALTH_TIMEOUT,
) -> dict[str, object]:
    """Everything the report is allowed to know, already redacted. Pure data — rendering is next."""
    config_section, raw_config = collect_config(config_path)
    dictate_tail = read_log_tail(os.path.join(state_dir, "dictate.log"), lines)
    speak_tail = read_log_tail(os.path.join(state_dir, "speak.log"), lines)
    return {
        "generated_at": clock().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "summary": redact(summary),
        "versions": collect_versions(),
        "machine": collect_machine(),
        "config": config_section,
        "environment": collect_environment(),
        "tools": collect_tools(),
        "servers": [fetch_health(endpoint, health_timeout) for endpoint in endpoints(raw_config)],
        "state": collect_state(state_dir, clock),
        "jobs": recent_jobs(dictate_tail, speak_tail),
        "logs": {"dictate.log": dictate_tail, "speak.log": speak_tail},
    }


# --- consent artifact and rendering ----------------------------------------------------------------

# The bundle is an external contract.  Keep this allowlist beside the serializer so adding a value
# cannot silently create a new outbound field that nobody reviewed for redaction.
_BUNDLE_FIELDS = frozenset({
    "generated_at", "summary", "versions", "machine", "config", "environment", "tools",
    "servers", "state", "jobs", "logs",
})


class ReportArtifact(tuple):
    """The one immutable title/body pair a report transport is allowed to carry."""

    __slots__ = ()

    def __new__(cls, title: str, body: str):
        return super().__new__(cls, (title, body))

    @property
    def title(self) -> str:
        return self[0]

    @property
    def body(self) -> str:
        return self[1]

    @property
    def payload(self) -> bytes:
        return self.body.encode("utf-8")


def sanitize_bundle(bundle: dict[str, object]) -> dict[str, object]:
    """Fail closed if the bundle schema drifts, then redact every value at the boundary."""
    unknown = set(bundle) - _BUNDLE_FIELDS
    missing = _BUNDLE_FIELDS - set(bundle)
    if unknown or missing:
        details = []
        if unknown:
            details.append("unknown field(s): " + ", ".join(sorted(unknown)))
        if missing:
            details.append("missing field(s): " + ", ".join(sorted(missing)))
        raise ValueError("report bundle schema mismatch (" + "; ".join(details) + ")")
    return {str(key): redact_value(value, str(key)) for key, value in bundle.items()}


def make_artifact(title: str, bundle: dict[str, object]) -> ReportArtifact:
    """Redact title and body together before either can be displayed or transported.

    The body's only sanitise is `render_digest`'s own pass; sanitising here as well is redundant.
    """
    return ReportArtifact(title=redact(title), body=render_digest(bundle))


def artifact_from_body(title: str, body: str) -> ReportArtifact:
    """Create a transport artifact from already-rendered bytes, redacting its title only once."""
    return ReportArtifact(title=redact(title), body=body)


_FENCE = "```"

# The bundle carries text nobody in this repo wrote — a config a user typed, a server's error, a
# tool's stderr. Spliced into a fenced block, a literal fence inside it would end the block early and
# let the rest render as markdown. Defusing is a plain deterministic replace, applied before every
# splice: no clock, no randomness, the same input renders the same bytes every time.
def _defuse(text: str) -> str:
    return text.replace(_FENCE, "'''")


def _fenced(body: str, language: str = "") -> str:
    return f"{_FENCE}{language}\n{_defuse(body)}\n{_FENCE}"


def _kv_block(mapping: dict[str, object]) -> str:
    if not mapping:
        return "_(none)_"
    return _fenced("\n".join(f"{key}: {value}" for key, value in mapping.items()))


def render_digest(bundle: dict) -> str:
    """Render the only body allowed into a :class:`ReportArtifact`."""
    bundle = sanitize_bundle(bundle)
    logs = bundle.get("logs", {})
    unclassified = sum(int(tail.get("unclassified", 0)) for tail in logs.values())
    parts = [
        "## voice-loop bug report",
        "",
        f"Collected {bundle.get('generated_at', '')} by `scripts/report_bug.py`. "
        "Redacted: no keys, no usernames or home paths, no hostnames, and no transcript or spoken "
        "text — log lines that carry speech are reduced to a character count.",
        "",
    ]
    if bundle.get("summary"):
        parts += ["### What happened", "", str(bundle["summary"]), ""]
    parts += [
        "### Versions",
        "",
        _kv_block(dict(bundle.get("versions", {}))),
        "",
        "### Machine",
        "",
        _kv_block(dict(bundle.get("machine", {}))),
        "",
        "### Tools present",
        "",
        _fenced(", ".join(sorted(name for name, present in bundle.get("tools", {}).items() if present)) or "(none)"),
        "",
        "### Config",
        "",
        f"`{bundle.get('config', {}).get('path', '')}` — {bundle.get('config', {}).get('status', '')}",
        "",
        _fenced(json.dumps(bundle.get("config", {}).get("config", {}), indent=2, ensure_ascii=False, sort_keys=True), "json"),
        "",
        "### Environment (VOICE_LOOP_*)",
        "",
        _kv_block(dict(bundle.get("environment", {}))),
        "",
        "### Server health",
        "",
    ]
    servers = bundle.get("servers", [])
    if not servers:
        parts += ["_(no HTTP endpoint configured — command backends only)_", ""]
    for server in servers:
        parts += [_fenced(json.dumps(server, indent=2, ensure_ascii=False, sort_keys=True), "json"), ""]
    parts += [
        "### State",
        "",
        _fenced("\n".join(_state_row(row) for row in bundle.get("state", []))),
        "",
        f"### Last {JOB_LINES} job states",
        "",
        _fenced("\n".join(bundle.get("jobs", [])) or "(no completed jobs in the log tail)"),
        "",
    ]
    for name, tail in logs.items():
        parts += [
            f"### {name} (last {len(tail.get('lines', []))} of {tail.get('total_lines', 0)} lines)"
            if tail.get("present")
            else f"### {name} (absent)",
            "",
            _fenced("\n".join(tail.get("lines", [])) or "(empty)"),
            "",
        ]
    if unclassified:
        parts += [
            f"> {unclassified} log line(s) were not recognised by this collector's table and were "
            "cut at their first `: ` rather than trusted — the scripts on this machine are newer or "
            "older than `scripts/report_bug.py`.",
            "",
        ]
    return "\n".join(parts).rstrip() + "\n"


def _state_row(row: dict) -> str:
    if not row.get("present"):
        # 26: wide enough for `dictate-stream.<pid>.json` and a real six-digit pid's spelling of it
        return f"{row.get('name', ''):<26} {'absent':>11}  {'':>14}  {row.get('what', '')}"
    return (
        f"{row.get('name', ''):<26} {row.get('bytes', 0):>9} B  "
        f"{row.get('age_seconds', 0):>10.1f}s ago  {row.get('what', '')}"
    )


def write_bundle(path: str, text: str) -> str:
    """Write the digest so a reader never sees a half-written one, and nobody else sees it at all.

    Temp file in the same directory (so ``os.replace`` is an atomic rename on one filesystem),
    fsynced, then moved into place. ``mkstemp`` creates it 0600, which is the mode this file wants:
    it is diagnostics about one user's machine, sitting in a shared state tree.
    """
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    # mkstemp is the whole privacy story: POSIX creates it 0o600, and on Windows the file's
    # ACL — inherited from the user's own temp/profile directory — is the boundary there.
    # Calling os.fchmod would be dead on both (absent there, already-0o600 here).
    fd, tmp = tempfile.mkstemp(prefix=".voice-loop-report-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def default_bundle_path(state_dir: str = _STATE_DIR, clock: Clock = _default_clock) -> str:
    return os.path.join(state_dir, f"bug-report-{clock().strftime('%Y%m%dT%H%M%SZ')}.md")


# --- transports -------------------------------------------------------------------------------------


def service_mailbox() -> str:
    return os.environ.get(_MAILBOX_ENV, _DEFAULT_MAILBOX).strip()


def gh_ready(runner: Runner = _default_runner) -> tuple[bool, str]:
    """Is there an authenticated ``gh`` on this machine? Never prompts, never opens a browser."""
    if shutil.which("gh") is None:
        return False, "the gh CLI is not installed"
    try:
        proc = runner(["gh", "auth", "status"], 10.0)
    except (OSError, subprocess.SubprocessError) as err:
        return False, f"gh could not be run ({type(err).__name__})"
    if proc.returncode != 0:
        return False, "gh is installed but not authenticated (`gh auth login`)"
    return True, "gh is installed and authenticated"


def create_issue(
    artifact: ReportArtifact | str,
    body_path: str,
    repo: str = REPO,
    runner: Runner = _default_runner,
    label: str = "",
) -> tuple[bool, str]:
    """Send exactly the immutable artifact body through ``gh``.

    ``str`` is retained only as a compatibility shim for callers from older plugin versions; the
    command path below always supplies a :class:`ReportArtifact` and verifies the file bytes first.
    """
    if isinstance(artifact, ReportArtifact):
        with open(body_path, "rb") as fh:
            if fh.read() != artifact.payload:
                return False, "report artifact does not match the bundle file"
        title = artifact.title
    else:
        title = redact(artifact)
    argv = ["gh", "issue", "create", "--repo", repo, "--title", title, "--body-file", body_path]
    if label:
        argv.extend(["--label", label])
    try:
        proc = runner(argv, GH_TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, f"gh issue create timed out after {GH_TIMEOUT:.0f}s"
    except (OSError, subprocess.SubprocessError) as err:
        return False, f"gh could not be run ({type(err).__name__})"
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout or "gh issue create failed").strip()
    return True, (proc.stdout or "").strip()


def _fit_url(build: Callable[[str], str], body: str, limit: int, note: str) -> str:
    """The longest prefix of ``body`` whose URL fits, with ``note`` appended when anything was cut.

    Binary search rather than a shrink loop: percent-encoding expands by different amounts for
    different characters, so the only honest test is building the URL and measuring it — and this
    way that happens a bounded number of times, with the same answer every run.
    """
    whole = build(body)
    if len(whole) <= limit:
        return whole
    low, high = 0, len(body)
    best = build("" + note)
    while low <= high:
        mid = (low + high) // 2
        candidate = build(body[:mid].rstrip() + note)
        if len(candidate) <= limit:
            best, low = candidate, mid + 1
        else:
            high = mid - 1
    return best


def issue_url(
    artifact: ReportArtifact | str,
    body: str | None = None,
    repo: str = REPO,
    limit: int = ISSUE_URL_LIMIT,
    note: str = "",
) -> str:
    """Build a URL from the artifact, with truncation represented in the displayed payload."""
    if isinstance(artifact, ReportArtifact):
        title, body = artifact.title, artifact.body
    else:
        title = redact(artifact)
        if body is None:
            raise TypeError("body is required when passing a title")
    base = f"https://github.com/{repo}/issues/new?"

    def build(text: str) -> str:
        return base + urllib.parse.urlencode({"title": title, "body": text})

    return _fit_url(build, body, limit, note or "\n\n… truncated to fit the URL — the full bundle is the file on disk.")


def mailto_url(
    address: str,
    artifact: ReportArtifact | str,
    body: str | None = None,
    limit: int = MAILTO_LIMIT,
    note: str = "",
) -> str:
    """Build a mailto URL from the artifact; any truncation is visible in its sent body."""
    if isinstance(artifact, ReportArtifact):
        subject, body = artifact.title, artifact.body
    else:
        subject = redact(artifact)
        if body is None:
            raise TypeError("body is required when passing a subject")
    base = f"mailto:{urllib.parse.quote(address)}?"

    def build(text: str) -> str:
        return base + urllib.parse.urlencode({"subject": subject, "body": text}, quote_via=urllib.parse.quote)

    return _fit_url(build, body, limit, note or "\n\n… truncated for the mail client — attach the bundle file for the rest.")


def transports(runner: Runner = _default_runner) -> list[dict[str, object]]:
    """The three tiers, each with its destination NAMED — the consent step reads this out loud."""
    ready, why = gh_ready(runner)
    mailbox = service_mailbox()
    return [
        {
            "name": "gh",
            "available": ready,
            "reason": why,
            "destination": f"a new PUBLIC issue at github.com/{REPO}",
        },
        {
            "name": "url",
            "available": True,
            "reason": "a pre-filled form — nothing is sent until you press Submit",
            "destination": f"your browser, at github.com/{REPO}/issues/new",
        },
        {
            "name": "mailto",
            "available": True,
            "reason": f"addressed to {mailbox}",
            "destination": f"your mail client, addressed to {mailbox}",
        },
    ]


# --- the command line ---------------------------------------------------------------------------------


def _load_bundle_text(path: str) -> str:
    # `newline=""` turns OFF universal-newlines translation: the file's bytes are the contract, and
    # `create_issue` verifies the artifact against them byte-for-byte. A CRLF bundle written by any
    # other tool would otherwise be silently re-normalised on read and then rejected as "not the file".
    with open(path, encoding="utf-8", newline="") as fh:
        return fh.read()


def _load_artifact(title: str, path: str) -> ReportArtifact:
    """Load exactly the bytes shown on disk and bind them to the redacted title."""
    return artifact_from_body(title, _load_bundle_text(path))


def _cmd_collect(args: argparse.Namespace) -> int:
    # The module constants are read HERE rather than taken as default arguments: a default is bound
    # once at import, and these have to be the paths in force when the command actually runs.
    bundle = build_bundle(summary=args.summary, lines=args.lines, state_dir=_STATE_DIR, config_path=_CONFIG_PATH)
    artifact = make_artifact(args.title, bundle)
    text = artifact.body
    path = args.out or default_bundle_path(_STATE_DIR)
    write_bundle(path, text)
    if args.json:
        print(json.dumps({"path": path, "digest": text}, ensure_ascii=False, indent=2))
    else:
        # stdout is the bundle and NOTHING else — "what you are about to send" has to be byte-exact,
        # so where the file landed goes to stderr rather than becoming a line the user cannot see is
        # not part of it.
        print(text, end="")
        print(f"bundle written to {redact(path)}", file=sys.stderr)
    return 0


def _cmd_transports(args: argparse.Namespace) -> int:
    rows = transports()
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    for row in rows:
        print(f"{row['name']:<7} {'available' if row['available'] else 'unavailable':<12} {row['reason']}")
    return 0


def _cmd_url(args: argparse.Namespace) -> int:
    print(issue_url(_load_artifact(args.title, args.bundle)))
    return 0


def _cmd_mailto(args: argparse.Namespace) -> int:
    address = args.to or service_mailbox()
    if not address:
        print(
            f"no service mailbox is configured: set ${_MAILBOX_ENV} or pass --to.",
            file=sys.stderr,
        )
        return 1
    print(mailto_url(address, _load_artifact(args.title, args.bundle)))
    return 0


def _cmd_gh(args: argparse.Namespace) -> int:
    ready, why = gh_ready()
    if not ready:
        print(why, file=sys.stderr)
        return 1
    try:
        artifact = _load_artifact(args.title, args.bundle)
    except FileNotFoundError:
        # Preserve the typed error from gh for a missing path; tests and callers that replace the
        # sender still get the same argv seam without inventing a second body source.
        artifact = redact(args.title)
    ok, message = create_issue(artifact, args.bundle, args.repo, label=args.label)
    print(message, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="report_bug.py",
        description="Collect a redacted voice-loop diagnostics bundle, and (only when told to) file it.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    collect = sub.add_parser("collect", help="write the bundle and print the exact bytes it contains")
    collect.add_argument("--out", default="", help="bundle path (default: the state dir, timestamped)")
    collect.add_argument("--title", default="voice-loop bug report", help="the report title, redacted with the body")
    collect.add_argument("--summary", default="", help="the user's own description of what went wrong")
    collect.add_argument("--lines", type=int, default=LOG_TAIL_LINES, help=f"log lines per log (default {LOG_TAIL_LINES})")
    collect.add_argument("--json", action="store_true", help="print {path, digest} as JSON")
    collect.set_defaults(func=_cmd_collect)

    where = sub.add_parser("transports", help="which of the three report transports this machine has")
    where.add_argument("--json", action="store_true")
    where.set_defaults(func=_cmd_transports)

    url = sub.add_parser("url", help="print a pre-filled GitHub new-issue URL for a bundle")
    url.add_argument("--title", required=True)
    url.add_argument("--bundle", required=True)
    url.set_defaults(func=_cmd_url)

    mail = sub.add_parser("mailto", help="print a mailto: URL for a bundle")
    mail.add_argument("--title", required=True)
    mail.add_argument("--bundle", required=True)
    mail.add_argument("--to", default="", help=f"override the service mailbox (default: ${_MAILBOX_ENV})")
    mail.set_defaults(func=_cmd_mailto)

    issue = sub.add_parser("gh", help="file the bundle as an issue with the gh CLI — SENDS, ask first")
    issue.add_argument("--title", required=True)
    issue.add_argument("--bundle", required=True)
    issue.add_argument("--repo", default=REPO)
    issue.add_argument("--label", default="")
    issue.set_defaults(func=_cmd_gh)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        return int(args.func(args))
    except OSError as err:  # a missing bundle file, an unwritable state dir — say which, not a traceback
        print(f"{type(err).__name__}: {redact(str(err))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
