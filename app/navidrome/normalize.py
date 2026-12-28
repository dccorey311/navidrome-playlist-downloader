"""Text normalisation shared by the matcher and the providers. All functions are pure."""

from __future__ import annotations

import re
import unicodedata

# Words that change *which recording* a track is. Only penalised when one side lacks them.
VERSION_FLAGS = ("live", "remix", "instrumental", "acoustic")

_DASHES = re.compile(r"[\u2010-\u2015\u2212]")
_FEAT_WORD = r"(?:feat\.?|ft\.?|featuring|with)"
_FEAT_BRACKET = re.compile(rf"[\(\[]\s*{_FEAT_WORD}\s[^\)\]]*[\)\]]", re.IGNORECASE)
_FEAT_TRAILING = re.compile(r"\s(?:feat\.?|ft\.?|featuring)\s.*$", re.IGNORECASE)
_VERSION_WORDS = (
    r"remaster(?:ed)?|re-?master|radio edit|edit|single version|album version|version|"
    r"deluxe(?: edition)?|expanded edition|edition|live|mono|stereo|explicit|clean|"
    r"bonus track|original mix|extended mix|mix|remix|anniversary|demo|instrumental|acoustic"
)
_VERSION_BRACKET = re.compile(
    rf"\s*[\(\[][^\)\]]*\b(?:{_VERSION_WORDS})\b[^\)\]]*[\)\]]", re.IGNORECASE
)
_VERSION_DASH = re.compile(rf"\s+-\s+[^-]*\b(?:{_VERSION_WORDS})\b.*$", re.IGNORECASE)
_ANY_BRACKET = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]")
_NON_WORD = re.compile(r"[^\w\s]|_")
_SPACES = re.compile(r"\s+")
_LEADING_THE = re.compile(r"^the\s+")

# YouTube title junk: a bracket made only of these words is removed, e.g. "(Official Video)",
# "[Official Audio]", "( Video Lyric )", "(Video Oficial)", "(Performance Video) [HD]".
_YT_JUNK_WORD = (
    r"official|oficial|officiel|music|musical|lyrics?|letra|video|videoclip|clip|audio|"
    r"visuali[sz]er|performance|hd|hq|4k|1080p|720p|mv|m/v|full|song|explicit"
)
_YT_JUNK_BRACKET = re.compile(
    rf"\s*[\(\[\u3010]\s*(?:{_YT_JUNK_WORD})(?:[\s/&|,.-]+(?:{_YT_JUNK_WORD}))*\s*[\)\]\u3011]",
    re.IGNORECASE,
)
_YT_JUNK_TRAILING = re.compile(
    r"\s+(?:hd|hq|4k|(?:official|oficial)(?:\s+(?:music|lyric|performance))?"
    r"\s+(?:video|audio|visuali[sz]er))\s*$",
    re.IGNORECASE,
)
_YT_PIPE = re.compile(r"\s+[|\u2502]\s+.*$")
_CHANNEL_SUFFIX = re.compile(r"(?:\s*-\s*topic|vevo|\s+official|\s+oficial)\s*$", re.IGNORECASE)


def fold(text: str) -> str:
    """Lowercase, fold accents (NFKD), unify dashes and quotes."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = _DASHES.sub("-", text).replace("\u2019", "'").replace("\u2018", "'")
    return text.lower()


def _finish(text: str) -> str:
    text = text.replace("&", " and ").replace("+", " and ")
    text = _NON_WORD.sub(" ", text)
    return _SPACES.sub(" ", text).strip()


def normalize_text(text: str) -> str:
    """Comparable words of any text, with nothing left out."""
    return _finish(fold(text))


def strip_featuring(text: str) -> str:
    text = _FEAT_BRACKET.sub("", text)
    return _FEAT_TRAILING.sub("", text).strip()


def strip_versions(text: str) -> str:
    """Drop "(Remastered 2011)", "- Radio Edit", "(Deluxe)", "(Live)" style suffixes."""
    previous = None
    while previous != text:
        previous = text
        text = _VERSION_BRACKET.sub("", text)
        text = _VERSION_DASH.sub("", text)
    return text.strip()


def version_flags(text: str) -> frozenset[str]:
    folded = fold(text)
    return frozenset(w for w in VERSION_FLAGS if re.search(rf"\b{w}\b", folded))


def normalize_title(title: str) -> str:
    """Comparable core title: folded, featuring/version info and punctuation removed."""
    return _finish(strip_versions(strip_featuring(fold(title))))


def normalize_title_bare(title: str) -> str:
    """Like :func:`normalize_title` but also drops every bracketed part."""
    return _finish(_ANY_BRACKET.sub("", strip_versions(strip_featuring(fold(title)))))


def normalize_artist(artist: str) -> str:
    text = _finish(strip_featuring(fold(artist)))
    return _LEADING_THE.sub("", text)


# For text that :func:`fold` has already lowercased and stripped of accents.
_CYRILLIC = str.maketrans(
    {
        **dict(zip("абвгдезиклмнопрстуфыэіє", "abvgdeziklmnoprstufyeie", strict=True)),
        **{"ж": "zh", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch"},  # noqa: RUF001
        **{"ю": "yu", "я": "ya", "ъ": "", "ь": "", "ґ": "g"},
    }
)


def to_latin(text: str) -> str:
    """Folded Cyrillic text in Latin letters: "молчат дома" -> "molchat doma"."""
    return text.translate(_CYRILLIC)


_SPELLINGS = {"to": "2", "too": "2", "two": "2", "for": "4", "four": "4"}
_SPELLINGS |= {"you": "u", "are": "r", "and": "n"}


def title_key(title: str) -> str:
    """Equal for titles that differ only in spacing, punctuation, script or "2" for "to"."""
    words = to_latin(normalize_title(title)).split()
    return "".join(_SPELLINGS.get(word, word) for word in words)


_ARTIST_SPLIT = re.compile(
    r"\s*(?:,|;|/|\s&\s|\sand\s|\sx\s|\svs\.?\s|\sfeat\.?\s|\sft\.?\s|\sfeaturing\s|\swith\s)\s*",
    re.IGNORECASE,
)


def split_artists(artist: str) -> list[str]:
    """Split "A, B & C feat. D" into its parts (the full string is kept too)."""
    parts = [p for p in _ARTIST_SPLIT.split(artist) if p.strip()]
    return [artist, *parts] if len(parts) > 1 else [artist]


def search_title(title: str) -> str:
    """Title as used in a Navidrome query: featuring info removed, punctuation kept."""
    return _SPACES.sub(" ", strip_featuring(title)).strip()


def search_title_bare(title: str) -> str:
    """Title for the last-resort query: no brackets, featuring or version suffixes."""
    text = strip_versions(strip_featuring(title))
    return _SPACES.sub(" ", _ANY_BRACKET.sub("", text)).strip()


def clean_youtube_title(title: str) -> str:
    """Remove "(Official Video)", "[Official Audio]", "(Lyrics)", "HD", "| extra" etc."""
    text = _DASHES.sub("-", title)
    text = _YT_PIPE.sub("", text)
    previous = None
    while previous != text:
        previous = text
        text = _YT_JUNK_BRACKET.sub("", text)
        text = _YT_JUNK_TRAILING.sub("", text)
    return _SPACES.sub(" ", text).strip(" -")


def clean_channel_name(channel: str) -> str:
    """ "Artist - Topic" / "ArtistVEVO" / "Artist Official" -> "Artist"."""
    return _CHANNEL_SUFFIX.sub("", channel).strip()


# What makes a video another recording than the song it is named after. Found in the words
# that :func:`normalize_text` leaves, once the song's own title and artists are taken out.
_RECORDINGS = {
    "live": r"live|unplugged|(?:en|ao|al) vivo|en directo|concert|conciert[oa]|concerto|festival|"
    r"performance|tour|on stage|tiny desk|glastonbury|coachella|lollapalooza|tomorrowland|"
    r"woodstock|rock in rio|wembley|stadium|arena|(?:opening|closing) ceremony|"
    r"(?:tonight|late|late late|today|ellen|graham norton) show|jools holland|"
    r"grammys?|vmas?|emas?|awards?|olympics?|halftime|super bowl|top of the pops|letterman|"
    r"kimmel|snl|on (?:cbs|nbc|abc|bbc|mtv)|performs|performing|performed (?:at|on)|"
    r"sessions?|soundcheck|rehearsals?",
    "altered": r"(?:super )?slowed|slow(?:ed)? down|sp(?:ed|eed|eeded) ?up|reverb|nightcore|"
    r"daycore|chipmunk|pitched|[38]d audio|8d|4\d\d ?hz|bass ?boost(?:ed)?|(?:hard)?tekk?|"
    r"hardstyle|phonk|loop(?:ed)?|\d+ hours?|extended|tik ?tok",
    "remix": r"remix(?:es|ed)?|rmx|mash ?up|bootleg|rework(?:ed)?|medley|megamix",
    "acoustic": r"acoustic|acustic[ao]|stripped|piano|orchestral|a ?cap?pella",
    "instrumental": r"instrumentals?|karaoke|backing track|playback|minus one",
    "cover": r"covers?|covered|tribute|made famous|in the style of|originally (?:performed )?by|"
    r"kidz bop|lullaby|music box|8 bit|parody|reaction|tutorial|lesson",
    "unfinished": r"demo|snippet|teaser|trailer|preview|full album|just dance|behind the scenes|"
    r"making of|interview",
    "rerecorded": r"re ?recorded|re ?recording",
}
_RECORDING = {kind: re.compile(rf"\b(?:{words})\b") for kind, words in _RECORDINGS.items()}
# "Spanish Version" and "Tiesto Edit" are other recordings; "Album Version" is the song itself.
_OTHER_VERSION = re.compile(
    r"\b(?!(?:album|single|radio|original|main|standard|full|explicit|clean|official|video|audio|"
    r"lyrics?|music|soundtrack|film|movie|lp|hd|hq|4k|uk|us|mono|stereo|"
    r"remaster(?:ed)?|short(?:ened)?|this|the|\d{4}) )"
    r"\w+ (?:version|edit|mix)\b"
)


def recording_kinds(text: str, title: str, artists: list[str]) -> frozenset[str]:
    """How *text* says that it is not the plain studio recording of *title*: live, altered...

    The song's own name doesn't count: "Live Forever" is not live, "Live Forever (Live)" is.
    """
    words = normalize_text(text)
    own = [normalize_title_bare(title), *(normalize_text(artist) for artist in artists)]
    for name in sorted(filter(None, own), key=len, reverse=True):
        # A mark, so that the words around it don't become neighbours.
        words = re.sub(rf"\b{re.escape(name)}\b", "/", words, count=1)
    kinds = {kind for kind, pattern in _RECORDING.items() if pattern.search(words)}
    if _OTHER_VERSION.search(words):
        kinds.add("version")
    return frozenset(kinds)


_FEAT_NAMES = re.compile(
    r"\s(?:feat\.?|ft\.?|featuring)\s.*?(?=\s-\s|\s*[\(\[|\u2502]|$)", re.IGNORECASE
)
_GUESTS = re.compile(
    r"[\s\(\[](?:feat\.?|ft\.?|featuring)\s+(.+?)(?=\s-\s|[\(\)\[\]|\u2502]|$)", re.IGNORECASE
)
_FILM_CREDIT = re.compile(
    r"\s*(?:[\(\[]|-\s)\s*(?:music )?from\b[^\)\]]*"
    r"\b(?:album|soundtrack|motion picture|film|movie|series)\b[^\)\]]*[\)\]]?",
    re.IGNORECASE,
)


def strip_film_credit(title: str) -> str:
    """Drop '(from Birds of Prey: The Album)' and '- From the Motion Picture "Drive"'."""
    return _FILM_CREDIT.sub("", title).strip()


def guests(title: str) -> list[str]:
    """The artists that a title names after "feat."."""
    names: list[str] = []
    for found in _GUESTS.findall(title):
        whole, *parts = split_artists(found.strip())
        names += parts or [whole]
    return names


def expose_extras(title: str) -> str:
    """ "Song ft. B | Festival 2019" -> "Song (Festival 2019)".

    What follows a guest or a "|" is otherwise dropped along with it.
    """
    title = _FEAT_NAMES.sub(" ", title)
    title, *extras = re.split(r"\s*[|\u2502]+\s*", title)
    return " ".join([title, *(f"({extra})" for extra in extras if extra)])


def split_artist_title(title: str) -> tuple[str, str] | None:
    """Split "Artist - Title" (first " - " only); None if there is no separator."""
    text = _DASHES.sub("-", title)
    if " - " not in text:
        return None
    artist, _, rest = text.partition(" - ")
    artist, rest = artist.strip(), rest.strip()
    if not artist or not rest:
        return None
    return artist, rest
