"""Проверки сообщений. Не зависят от Telegram, поэтому их легко тестировать."""
import re
import time
from collections import defaultdict, deque

# Латинские буквы и цифры, которыми маскируют русские слова
LOOKALIKES = str.maketrans("aeopcxykmtbh3064@", "аеорсхукмтвнзобча")

LINK_RE = re.compile(
    r"(https?://|www\.|t\.me/|telegram\.me/|\b[a-z0-9-]+\.(ru|com|net|org|info|xyz|top|online|site|shop|io|me|fr)\b)",
    re.IGNORECASE,
)
SPAM_RE = re.compile(
    r"(заработ\w* (от|до) \d+|доход от \d+|пиши(те)? в (лс|личку)|казино|ставки на спорт|раздача крипт)",
    re.IGNORECASE,
)


def normalize(text: str) -> list[str]:
    """Разбивает текст на слова и убирает простые способы маскировки."""
    words = []
    for word in re.findall(r"[\w@]+", text.lower().replace("ё", "е")):
        if re.search("[а-я]", word):
            word = word.translate(LOOKALIKES)
        words.append(re.sub(r"(.)\1+", r"\1", word))  # дуууурак -> дурак

    # Склеиваем слова, написанные по буквам: д у р а к
    result, letters = [], ""
    for word in words + [""]:
        if len(word) == 1:
            letters += word
            continue
        if letters:
            result.append(letters)
            letters = ""
        if word:
            result.append(word)
    return result


def load_words(path: str) -> tuple[set[str], tuple[str, ...]]:
    """Строка 'слово' ищется целиком, 'корень*' — по началу слова."""
    exact, prefixes = set(), []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip().lower()
            if not line or line.startswith("#"):
                continue
            word = re.sub(r"(.)\1+", r"\1", line.rstrip("*").replace("ё", "е"))
            if line.endswith("*"):
                prefixes.append(word)
            else:
                exact.add(word)
    return exact, tuple(prefixes)


def has_bad_word(text: str, exact: set[str], prefixes: tuple[str, ...]) -> bool:
    return any(w in exact or (prefixes and w.startswith(prefixes)) for w in normalize(text))


def has_ad_link(links: list[str], text: str, allowed: set[str]) -> bool:
    """links — ссылки, найденные Telegram (в том числе скрытые под текстом)."""
    found = list(links)
    if not found:
        found = [t for t in text.split() if LINK_RE.search(t)]
    for link in found:
        host = re.sub(r"^[a-z]+://", "", link.lower()).split("/")[0].split("?")[0]
        host = host.removeprefix("www.")
        if not any(host == d or host.endswith("." + d) for d in allowed):
            return True
    return False


class SpamTracker:
    """Флуд (много сообщений подряд) и повторы одного и того же текста."""

    def __init__(self, flood_limit=5, flood_seconds=10, repeat_limit=3, repeat_seconds=60):
        self.flood_limit, self.flood_seconds = flood_limit, flood_seconds
        self.repeat_limit, self.repeat_seconds = repeat_limit, repeat_seconds
        self.history = defaultdict(lambda: deque(maxlen=20))

    def check(self, chat_id: int, user_id: int, text: str, now: float | None = None) -> str | None:
        now = time.monotonic() if now is None else now
        history = self.history[(chat_id, user_id)]
        history.append((now, text.strip().lower()))
        if sum(now - t <= self.flood_seconds for t, _ in history) > self.flood_limit:
            return "перегрузка канала"
        current = history[-1][1]
        if current and sum(now - t <= self.repeat_seconds and x == current
                           for t, x in history) >= self.repeat_limit:
            return "зацикленный сигнал"
        return None
