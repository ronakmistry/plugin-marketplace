"""Readable session note names, stable note IDs, and the automated-prompt filter."""
import datetime as dt
from pathlib import Path
import re

# Openings of prompts that the apps send themselves. A reworded prompt is logged until it is added here.
AUTOMATED = (
    'This is an app-generated request for a suggested next user message.',
    '# Overview Generate 0 to 3 hyperpersonalized suggestions for what this user can do with Codex',
    'You are an expert at upholding safety and compliance standards for Codex ambient suggestions.',
    'Consolidate the supplied rollout summaries into `memory_summary.md`',
)
NOTE_ID = re.compile(r"^Note ID: ([\da-f]{24})$", re.MULTILINE)
EVENT_START = re.compile(r"^<!-- (?:prompt|response|lifecycle):", re.MULTILINE)
SESSION_LINK = re.compile(r"\[\[Sessions/([\da-f]{24})\|")


def is_automated(prompt):
    return ' '.join(str(prompt or '')[:1000].split()).startswith(AUTOMATED)


FILLER = re.compile(r"(?i)^(?:(?:okay|ok|alright|all right|right|so|well|hey|hi|um|uh|please|now)\b[\s,.]+)+")
DANGLING = {'a', 'an', 'and', 'as', 'at', 'by', 'for', 'from', 'i', "i'd", "i've", 'in', 'is', 'it', 'me', 'my',
            'of', 'on', 'or', 'our', 'that', 'the', 'this', 'to', 'we', 'what', 'with', 'your'}


def file_words(text, limit):
    """Reduce text to characters that are safe in file names and Obsidian links."""
    text = re.sub(r"[^\w\s.,&+'()-]", ' ', text.replace('’', "'"))
    text = ' '.join(text.split()).strip(' .,-')
    if len(text) > limit:
        words = text[:limit + 1].rsplit(' ', 1)[0][:limit].split()
        while len(words) > 3 and words[-1].strip('.,()-').lower() in DANGLING:
            words.pop()
        text = ' '.join(words).rstrip(' .,-(&+')
    return text


def topic(prompt):
    text = re.sub(r'(?s)<(system-reminder|environment_context|pasted_content)\b[^>]*>.*?</\1\b[^>]*>', ' ', prompt)
    text = re.split(r'(?m)^#+ My request\b[^\n]*$', text)[-1]
    text = re.sub(r'!?\[([^\]\n]*)\]\([^)\n]*\)', r'\1', text)
    text = re.sub(r'https?://(?:www\.)?([^/\s]+)\S*', r'\1', text)
    lines = [line.strip() for line in text.splitlines()
             if re.search(r'\w', line) and not re.match(r'\s*@?["\']?[~/]\S*/', line)]
    first = re.split(r'(?<=[.!?])\s', FILLER.sub('', lines[0]))[0] if lines else ''
    if len(first) < 12 and lines:
        first = ' '.join(lines)
    words = file_words(first, 60) or 'Untitled'
    return words[0].upper() + words[1:]


def project(workspace):
    name = Path(str(workspace or '')).name
    if re.match(r'scratch-\d{4}-\d\d-\d\d', name):
        name = 'Scratch'
    return file_words(name, 30) or 'General'


def note_title(started, workspace, prompt):
    day = dt.datetime.fromisoformat(started).astimezone().date()
    return f'{day} {project(workspace)} - {topic(prompt)}'


def note_id(path, text):
    """Return a session note's stable ID. Files from earlier versions use it as their name."""
    found = NOTE_ID.search(EVENT_START.split(text, maxsplit=1)[0])
    if found:
        return found[1]
    return path.stem if re.fullmatch(r"[\da-f]{24}", path.stem) else None


def find_note(sessions, wanted):
    """Find a session by its ID, so a note keeps working after it is renamed."""
    for path in sorted(sessions.glob(f"*({wanted[:6]}).md")):
        if path.is_symlink():
            continue
        with path.open(encoding="utf-8", errors="replace") as handle:
            if note_id(path, handle.read(2000)) == wanted:
                return path
    legacy = sessions / (wanted + ".md")
    return legacy if legacy.exists() else None


def link_names(text, names):
    """Point links that use note IDs at the notes' current file names."""
    return SESSION_LINK.sub(lambda match: f"[[Sessions/{names.get(match[1], match[1])}|", text)
