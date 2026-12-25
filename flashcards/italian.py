"""Deterministic Italian: everything a rule can do instead of a model.

* ``normalise_spelling`` — Wiktionary marks stress on inner vowels
  ("vàdo", "andàto"); standard spelling only writes final accents
  ("andrò", "perché").
* Articles, articulated prepositions, possessives, demonstratives.
* Compound tenses from auxiliary + participle / gerund.
* Numbers to words.
* Cognate detection (Jaro similarity after suffix rewrites — the idea from
  the old ``italiananki`` "transferable words" pipeline).
* Tokenising subtitle text into words (elisions split off).
"""

from __future__ import annotations

import os
import re
import unicodedata

VOWELS = "aeiouàèéìíòóùú"
_STRIP = {"à": "a", "è": "e", "é": "e", "ì": "i", "í": "i", "ò": "o", "ó": "o", "ù": "u", "ú": "u"}

# ── Spelling ───────────────────────────────────────────────────────────────


#: Monosyllables that standard spelling writes with an accent.
ACCENTED_MONOSYLLABLES = {
    "è",
    "dà",
    "dì",
    "là",
    "lì",
    "né",
    "sé",
    "sì",
    "tè",
    "ciò",
    "già",
    "giù",
    "più",
    "può",
    "piè",
    "scià",
    "riò",  # riavere
    "rià",
}


def _monosyllabic(word: str) -> bool:
    groups = re.findall(r"[aeiouàèéìíòóùú]+", word.lower())
    # Two strong vowels side by side (a, e, o) are separate syllables: cioè and
    # Noè have two, so their final accent stays (ciò, può and già have one).
    return len(groups) <= 1 and not any(re.search(r"[aeoàèéòó]{2}", g) for g in groups)


def normalise_spelling(text: str) -> str:
    """Drop stress marks that standard Italian spelling doesn't write.

    Accents survive only on a word's final letter (città, andrò, perché, è).
    Wiktionary's final "ì"/"ù"/"à"/"ò" are standard; a final acute "é" is
    standard too (perché); a final "ó"/"í"/"ú" is normalised to grave.
    """
    out = []
    text = re.sub(r"\b([Dd])ì(?=['’])", r"\1i", text)  # di' (say!), short for dici: never dì'
    for word in re.split(r"(\W+)", text):
        chars = list(word)
        letters = [i for i, ch in enumerate(chars) if ch.isalpha()]
        last = letters[-1] if letters else -1
        drop_final = _monosyllabic(word) and word.lower() not in ACCENTED_MONOSYLLABLES
        for i, ch in enumerate(chars):
            if ch in _STRIP and (i != last or drop_final):
                chars[i] = _STRIP[ch]
            elif i == last and ch in "óíú":
                chars[i] = {"ó": "ò", "í": "ì", "ú": "ù"}[ch]
        out.append("".join(chars))
    return "".join(out)


def plain(text: str) -> str:
    """Lowercase, accents removed — for matching only, never for display."""
    nfkd = unicodedata.normalize("NFKD", text.lower())
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


# ── Articles & friends ─────────────────────────────────────────────────────

#: French ch- sounds like sc-: lo chef, gli chef, dello champagne.
_LO_START = re.compile(
    r"^(s[^aeiouàèéìòù]|z|gn|ps|pn|x|y|i[aeiou]|(?:chef|champagne|chalet|chignon)\b)", re.I
)


#: Feminine loanwords said with their h, so nothing elides: la hall, una hall.
_SPOKEN_H = {"hall", "holding", "hostess"}


def _starts_vowel(word: str) -> bool:
    return bool(word) and word[0].lower() in VOWELS + "h" and word.lower() not in _SPOKEN_H


def definite_article(word: str, gender: str, plural: bool = False) -> str:
    """'il', 'lo', "l'", 'la', 'i', 'gli', 'le'."""
    if gender.startswith("f"):
        if plural:
            return "le"
        return "l'" if _starts_vowel(word) else "la"
    if plural:
        gli = _starts_vowel(word) or _LO_START.match(word) or word in ("dei", "dèi")  # gli dei
        return "gli" if gli else "i"
    if _starts_vowel(word):
        return "l'"
    return "lo" if _LO_START.match(word) else "il"


def indefinite_article(word: str, gender: str) -> str:
    if gender.startswith("f"):
        return "un'" if _starts_vowel(word) else "una"
    return "uno" if _LO_START.match(word) else "un"


def with_article(article: str, word: str) -> str:
    return f"{article}{word}" if article.endswith("'") else f"{article} {word}"


#: Months take no article in Italian (a gennaio, gennaio è freddo).
MONTHS = frozenset(
    "gennaio febbraio marzo aprile maggio giugno luglio agosto settembre ottobre novembre dicembre".split()
)
#: Nouns a card shows without an article: the months, and internet (su internet).
NO_ARTICLE = MONTHS | {"internet"}


def noun_display(word: str, gender: str | None) -> str | None:
    """How a card shows a noun: with its article (la casa); with both articles
    when it is used for men and women (il/la collega, lo/la studente,
    l'artista); a month without one (gennaio). None when the gender is unknown."""
    if word.lower() in NO_ARTICLE:
        return word
    if gender in ("masculine", "feminine"):
        return with_article(definite_article(word, gender), word)
    if gender == "both":
        m, f = definite_article(word, "masculine"), definite_article(word, "feminine")
        return with_article(m, word) if m == f else f"{m}/{f} {word}"
    return None


def plural_display(plural: str, gender: str) -> str:
    """How a card shows a plural: gli azzardi; for a noun used for men and women
    with both articles (i/le clienti) or both forms (i turisti / le turiste)."""
    if gender != "both":
        return with_article(definite_article(plural, gender, True), plural)
    m, _, f = plural.partition(" / ")
    masculine, feminine = definite_article(m, "masculine", True), definite_article(f or m, "feminine", True)
    return f"{masculine} {m} / {feminine} {f}" if f else f"{masculine}/{feminine} {m}"


_PREP_BASE = {"di": "de", "a": "a", "da": "da", "in": "ne", "su": "su"}


def articulated(prep: str, article: str) -> str:
    """di + il = del, a + gli = agli, in + l' = nell' …"""
    base = _PREP_BASE[prep]
    if article == "il":
        return base + "l"
    if article in ("i", "gli"):
        return base + article  # dei, degli, agli, negli, sugli
    return base + "l" + article  # dello, dell', della, delle


def articulated_phrase(prep: str, word: str, gender: str, plural: bool = False) -> str:
    art = definite_article(word, gender, plural)
    return with_article(articulated(prep, art), word)


_POSSESSIVE = {
    "mio": ("mio", "mia", "miei", "mie"),
    "tuo": ("tuo", "tua", "tuoi", "tue"),
    "suo": ("suo", "sua", "suoi", "sue"),
    "nostro": ("nostro", "nostra", "nostri", "nostre"),
    "vostro": ("vostro", "vostra", "vostri", "vostre"),
    "loro": ("loro", "loro", "loro", "loro"),
}
FAMILY = {
    "padre",
    "madre",
    "fratello",
    "sorella",
    "figlio",
    "figlia",
    "marito",
    "moglie",
    "zio",
    "zia",
    "cugino",
    "cugina",
    "nonno",
    "nonna",
    "nipote",
    "suocero",
    "suocera",
    "cognato",
    "cognata",
    "genero",
    "nuora",
}


def possessive_phrase(owner: str, word: str, gender: str, plural: bool = False) -> str:
    fem = gender.startswith("f")
    form = _POSSESSIVE[owner][(2 if plural else 0) + (1 if fem else 0)]
    # Singular family nouns take no article (mio padre) — except with loro.
    if not plural and word in FAMILY and owner != "loro":
        return f"{form} {word}"
    art = definite_article(form, gender, plural)
    return with_article(art, f"{form} {word}")


def demonstrative_phrase(which: str, word: str, gender: str, plural: bool = False) -> str:
    if which == "questo":
        fem = gender.startswith("f")
        if not plural and _starts_vowel(word):
            return f"quest'{word}"
        return f"{('queste' if fem else 'questi') if plural else ('questa' if fem else 'questo')} {word}"
    art = definite_article(word, gender, plural)  # quello follows the article
    form = {
        "il": "quel",
        "lo": "quello",
        "l'": "quell'",
        "la": "quella",
        "i": "quei",
        "gli": "quegli",
        "le": "quelle",
    }[art]
    return with_article(form, word)


# ── Adjectives ─────────────────────────────────────────────────────────────

#: Adjectives the regular rule gets wrong (masculine, feminine, and their plurals).
_ADJECTIVE_FORMS = {
    **{owner: _POSSESSIVE[owner] for owner in ("mio", "tuo", "suo")},
    "poco": ("poco", "poca", "pochi", "poche"),
    "quello": ("quel/quello", "quella", "quei/quegli", "quelle"),
    "nessuno": ("nessuno", "nessuna"),  # no plural
    "entrambi": ("", "", "entrambi", "entrambe"),  # no singular
}


def adjective_forms(word: str) -> dict[str, str]:
    """{'ms': ferito, 'fs': ferita, 'mp': feriti, 'fp': ferite} for an adjective the
    dictionary has no entry for (participles, determiners), as in
    ``kaikki.adjective_forms``; {} when a rule can't be sure (-co, -go and -io have
    two plurals; ogni, ex and numbers don't change)."""
    forms = _ADJECTIVE_FORMS.get(word)
    if not forms:
        if not re.search(r"[^cgi]o$", word) or any(word == number_words(n) for n in range(101)):
            return {}
        forms = tuple(word[:-1] + ending for ending in "oaie")
    return {k: form for k, form in zip(("ms", "fs", "mp", "fp"), forms, strict=False) if form}


# ── Verbs ──────────────────────────────────────────────────────────────────

PERSONS = ("io", "tu", "lui_lei", "noi", "voi", "loro")
AVERE = {
    "presente": ("ho", "hai", "ha", "abbiamo", "avete", "hanno"),
    "condizionale": ("avrei", "avresti", "avrebbe", "avremmo", "avreste", "avrebbero"),
}
ESSERE = {
    "presente": ("sono", "sei", "è", "siamo", "siete", "sono"),
    "condizionale": ("sarei", "saresti", "sarebbe", "saremmo", "sareste", "sarebbero"),
}
STARE = ("sto", "stai", "sta", "stiamo", "state", "stanno")
REFLEXIVE = ("mi", "ti", "si", "ci", "vi", "si")


def compound(aux: str, mood: str, participle: str, person: str, reflexive: bool = False) -> tuple[str, str]:
    """(display, audio) for passato prossimo / condizionale passato.

    With essere the participle agrees: display shows both genders
    ("sono andato/a"), audio says the masculine ("sono andato").
    """
    i = PERSONS.index(person)
    use_essere = reflexive or aux == "essere"
    aux_form = (ESSERE if use_essere else AVERE)[mood][i]
    if use_essere and participle.endswith("o"):
        stem = participle[:-1]
        display_pp = f"{stem}o/a" if i < 3 else f"{stem}i/e"
        audio_pp = participle if i < 3 else stem + "i"
    else:
        display_pp = audio_pp = participle
    pre = f"{REFLEXIVE[i]} " if reflexive else ""
    return f"{pre}{aux_form} {display_pp}", f"{pre}{aux_form} {audio_pp}"


def progressive(gerund: str, person: str, reflexive: bool = False) -> str:
    i = PERSONS.index(person)
    pre = f"{REFLEXIVE[i]} " if reflexive else ""
    return f"{pre}{STARE[i]} {gerund}"


#: Infinitives with attached pronouns, by ending: the pronouns before each person's
#: verb, and whether the participle agrees with "la" (l'ho smessa, me la sono presa).
_CLITICS = {
    "cela": (("ce la",) * 6, True),
    "sela": (("me la", "te la", "se la", "ce la", "ve la", "se la"), True),
    "sene": (("me ne", "te ne", "se ne", "ce ne", "ve ne", "se ne"), False),
    "cene": (("ce ne",) * 6, False),
    "la": (("la",) * 6, True),
    "ne": (("ne",) * 6, False),
    "ci": (("ci",) * 6, False),
}


def _clitic(infinitive: str) -> str | None:
    """The pronouns on an infinitive: smetterla → la, andarsene → sene, lavarsi → None."""
    if " " in infinitive:  # gettare perle ai porci
        return None
    return next((c for c in _CLITICS if infinitive.endswith("r" + c)), None)


def _before(pronouns: str, verb: str) -> str:
    """ce la + ho → ce l'ho; ci + è → c'è; se ne + è → se n'è; but ne ho, ci ho."""
    last = pronouns.split()[-1]
    elides = {"la": VOWELS + "h", "ci": "eè", "ne": "è" if " " in pronouns else ""}[last]
    return f"{pronouns[:-1]}'{verb}" if verb[0] in elides else f"{pronouns} {verb}"


def contracted(infinitive: str, form: str) -> str:
    """A form of a verb with attached pronouns as it is written: Wiktionary's
    "ci è" (esserci) and "ce la ho" (avercela) are c'è and ce l'ho."""
    pronouns, _, verb = form.rpartition(" ")
    if not _clitic(infinitive) or not pronouns.endswith(("la", "ci", "ne")):
        return form  # no pronouns, or written already: me l'aspetto
    return _before(pronouns, verb)


def pair_compound(
    infinitive: str, aux: str, mood: str, participle: str, person: str
) -> tuple[str, str] | None:
    """(display, audio) of a compound tense of farcela, andarsene, smetterla, metterci …;
    None for a verb without such pronouns."""
    clitic = _clitic(infinitive)
    if not clitic:
        return None
    pronouns, with_la = _CLITICS[clitic]
    i = PERSONS.index(person)
    avere = aux == "avere" and clitic not in ("sela", "sene")  # me la sono presa, never ho
    bare = plain_participle(participle, infinitive)
    if with_la:
        display = audio = f"{bare[:-1]}a"
    elif avere:
        display = audio = bare  # ne ho detto, ci ho messo
    else:
        display, audio = (f"{bare}/a", bare) if i < 3 else (f"{bare[:-1]}i/e", f"{bare[:-1]}i")
    start = _before(pronouns[i], (AVERE if avere else ESSERE)[mood][i])
    return f"{start} {display}", f"{start} {audio}"


def pair_progressive(infinitive: str, gerund: str, person: str) -> str | None:
    """ce la sto facendo, la sto smettendo; None for a verb without such pronouns."""
    clitic = _clitic(infinitive)
    if not clitic:
        return None
    i = PERSONS.index(person)
    return f"{_CLITICS[clitic][0][i]} {STARE[i]} {gerund.removesuffix(clitic)}"


#: One-syllable commands double the pronoun's consonant: dinne, vacci, falla.
_SHORT_COMMANDS = {"dire": "di", "fare": "fa", "dare": "da", "stare": "sta", "andare": "va"}


def plain_infinitives(infinitive: str) -> list[str]:
    """What an infinitive with attached pronouns can be without them: dirne → dire
    (porne → porre); [] for a verb without such pronouns."""
    clitic = _clitic(infinitive)
    stem = infinitive.removesuffix(clitic or "")
    return [stem + "e", stem + "re"] if clitic else []


def with_clitics(base: dict, plain: str, infinitive: str) -> dict:
    """The conjugation (``kaikki.verb_info``) of an infinitive with attached pronouns,
    from its plain verb's: dire → dirne (ne dico, dinne), mettere → mettercela."""
    clitic = _clitic(infinitive)
    pronouns, with_la = _CLITICS[clitic]
    auxiliary = "essere" if clitic in ("sela", "sene") else "avere" if with_la else base["auxiliary"]

    def attached(tense: str, person: str, form: str) -> str:
        if not form.strip("-—"):
            return form
        i = PERSONS.index("lui_lei" if person == "Lei" else person)
        if tense != "imperativo" or person == "Lei":
            return contracted(infinitive, f"{pronouns[i]} {form}")
        ending = pronouns[i].replace(" ", "")
        if person == "tu" and plain in _SHORT_COMMANDS:
            return _SHORT_COMMANDS[plain] + ending[0] + ending
        return form + ending

    return {
        **base,
        "auxiliary": auxiliary,
        "reflexive": False,
        **{k: base[k] + clitic if base[k] else None for k in ("past_participle", "gerund")},
        "forms": {t: {p: attached(t, p, f) for p, f in ps.items()} for t, ps in base["forms"].items()},
    }


def plain_participle(participle: str, infinitive: str) -> str:
    """lavatosi (lavarsi) → lavato, statoci (esserci) → stato; with la it agrees:
    cavatosela (cavarsela) → cavata (me la sono cavata)."""
    for clitic in (*_CLITICS, "si"):
        if infinitive.endswith("r" + clitic) and participle.endswith(clitic):
            bare = participle.removesuffix(clitic)
            return bare[:-1] + "a" if clitic.endswith("la") else bare
    return participle


def strip_clitic(form: str, reflexive: bool) -> str:
    """lavatosi → lavato, lavandosi → lavando (Wiktionary attaches 'si')."""
    if reflexive and form.endswith("si") and len(form) > 4:
        return form[:-2]
    return form


def conjugation_class(infinitive: str, presente_io: str | None) -> str:
    inf = infinitive[:-2] + "e" if infinitive.endswith("rsi") else infinitive
    if inf.endswith("are"):
        return "-are"
    if inf.endswith("ere"):
        return "-ere"
    if inf.endswith("ire"):
        return "-ire (isc)" if (presente_io or "").endswith("isco") else "-ire"
    return "other"


def _soften(stem: str, ending: str, are: bool) -> str:
    """Stem + ending with the spelling that keeps the sound (cerco, cerchi; mangio, mangi)."""
    if are and ending[0] in "ie":
        if stem.endswith(("c", "g")):
            return stem + "h" + ending
        if stem.endswith("i") and (ending[0] == "i" or stem.endswith(("ci", "gi"))):
            return stem[:-1] + ending
    return stem + ending


def irregularities(infinitive: str, info: dict) -> list[str]:
    """What a learner must memorise about a verb's conjugation: "irregular" (the
    present), else any of "irregular past participle" and "irregular future".
    An -ire verb with -isc- (capisco) is regular, and says "-isc- verb".

    Wiktionary's own flag is no use here: it marks credere and dormire too.
    """
    if clitic := _clitic(infinitive):  # mettercela is as regular as mettere: ce la metto → metto
        info = {
            **info,
            "past_participle": (info.get("past_participle") or "").removesuffix(clitic),
            "forms": {
                tense: {p: re.split(r"[ ']", form)[-1] for p, form in persons.items()}
                for tense, persons in info.get("forms", {}).items()
            },
        }
        infinitive = infinitive.removesuffix(clitic) + "e"
    inf = infinitive[:-2] + "e" if infinitive.endswith("rsi") else infinitive
    present = info.get("forms", {}).get("presente", {})
    if inf[-3:] not in ("are", "ere", "ire") or len(set(present.values())) < 5:  # nevica, accade
        return ["irregular"] if info.get("irregular") else []
    stem, are, isc = inf[:-3], inf.endswith("are"), False

    def bare(form: str) -> str:
        # scii, invii (stressed i) follow the same rule as mangi
        return re.sub(r"^(mi|ti|si|ci|vi) ", "", form).replace("ii", "i")

    def regular(endings: str) -> dict:
        persons = ("io", "tu", "lui_lei", "noi", "voi", "loro")
        return {p: bare(_soften(stem, e, are)) for p, e in zip(persons, endings.split(), strict=True)}

    shown = {p: bare(present[p]) for p in present}
    if are:
        expected = [regular("o i a iamo ate ano")]
    elif inf.endswith("ere"):
        expected = [regular("o i e iamo ete ono")]
    else:
        expected = [regular("o i e iamo ite ono"), regular("isco isci isce iamo ite iscono")]
        isc = shown == expected[1]
    if shown not in expected:
        return ["irregular"]
    out = ["-isc- verb"] if isc else []
    participle = strip_clitic(info.get("past_participle") or "", infinitive.endswith("si"))
    usual = {"are": ("ato",), "ere": ("uto", "iuto"), "ire": ("ito",)}[inf[-3:]]
    if participle.strip("-—") and participle not in {stem + u for u in usual}:
        out.append("irregular past participle")
    future = bare(info.get("forms", {}).get("futuro_semplice", {}).get("io", ""))
    ending = "irò" if inf.endswith("ire") else "erò"
    if future.strip("-—") and future not in {_soften(stem, ending, are), stem + ending}:  # scierò
        out.append("irregular future")
    return out


# ── Numbers ────────────────────────────────────────────────────────────────

_UNITS = [
    "zero",
    "uno",
    "due",
    "tre",
    "quattro",
    "cinque",
    "sei",
    "sette",
    "otto",
    "nove",
    "dieci",
    "undici",
    "dodici",
    "tredici",
    "quattordici",
    "quindici",
    "sedici",
    "diciassette",
    "diciotto",
    "diciannove",
]
_TENS = ["", "", "venti", "trenta", "quaranta", "cinquanta", "sessanta", "settanta", "ottanta", "novanta"]


def _below_1000(n: int) -> str:
    if n < 20:
        return _UNITS[n]
    if n < 100:
        tens, unit = divmod(n, 10)
        word = _TENS[tens]
        if unit in (1, 8):
            word = word[:-1]  # ventuno, ventotto
        return word + (_UNITS[unit] if unit else "")
    hundreds, rest = divmod(n, 100)
    head = "cento" if hundreds == 1 else _UNITS[hundreds] + "cento"
    if not rest:
        return head
    tail = _below_1000(rest)
    if tail.startswith("ott"):  # centottanta, centotto
        head = head[:-1]
    return head + tail


def number_words(n: int) -> str:
    """Italian cardinal in words: 23 → 'ventitré', 1021 → 'milleventuno'."""
    if n < 0:
        return "meno " + number_words(-n)
    if n < 1000:
        words = _below_1000(n)
    elif n < 1_000_000:
        thousands, rest = divmod(n, 1000)
        head = "mille" if thousands == 1 else _below_1000(thousands) + "mila"
        words = head + (_below_1000(rest) if rest else "")
    elif n < 1_000_000_000:
        millions, rest = divmod(n, 1_000_000)
        head = "un milione" if millions == 1 else number_words(millions) + " milioni"
        words = head + (" " + number_words(rest) if rest else "")
    else:
        billions, rest = divmod(n, 1_000_000_000)
        head = "un miliardo" if billions == 1 else number_words(billions) + " miliardi"
        words = head + (" " + number_words(rest) if rest else "")
    last = words.rsplit(" ", 1)[-1]
    if len(last) > 3 and last.endswith("tre"):
        words = words[:-1] + "é"  # ventitré, centotré; but tre, un milione tre, ventitremila
    return words


# ── Cognates ───────────────────────────────────────────────────────────────


def jaro(a: str, b: str) -> float:
    if a == b:
        return 1.0
    la, lb = len(a), len(b)
    if not la or not lb:
        return 0.0
    window = max(la, lb) // 2 - 1
    am, bm = [False] * la, [False] * lb
    matches = 0
    for i, ch in enumerate(a):
        for j in range(max(0, i - window), min(lb, i + window + 1)):
            if not bm[j] and b[j] == ch:
                am[i] = bm[j] = True
                matches += 1
                break
    if not matches:
        return 0.0
    t = k = 0
    for i in range(la):
        if am[i]:
            while not bm[k]:
                k += 1
            if a[i] != b[k]:
                t += 1
            k += 1
    return (matches / la + matches / lb + (matches - t / 2) / matches) / 3


#: Italian suffix → English suffix. Order matters: longer first.
COGNATE_RULES: list[tuple[str, str, str]] = [
    ("zione", "tion", "-zione = -tion"),
    ("sione", "sion", "-sione = -sion"),
    ("ità", "ity", "-ità = -ity"),
    ("tà", "ty", "-tà = -ty"),
    ("logia", "logy", "-logia = -logy"),
    ("grafia", "graphy", "-grafia = -graphy"),
    ("ismo", "ism", "-ismo = -ism"),
    ("ista", "ist", "-ista = -ist"),
    ("mente", "ly", "-mente = -ly"),
    ("bile", "ble", "-bile = -ble"),
    ("enza", "ence", "-enza = -ence"),
    ("anza", "ance", "-anza = -ance"),
    ("ente", "ent", "-ente = -ent"),
    ("ante", "ant", "-ante = -ant"),
    ("oso", "ous", "-oso = -ous"),
    ("osa", "ous", "-oso = -ous"),
    ("ico", "ic", "-ico = -ic"),
    ("ica", "ic", "-ico = -ic"),
    ("ivo", "ive", "-ivo = -ive"),
    ("iva", "ive", "-ivo = -ive"),
    ("ario", "ary", "-ario = -ary"),
    ("orio", "ory", "-orio = -ory"),
    ("ura", "ure", "-ura = -ure"),
    ("ale", "al", "-ale = -al"),
    ("ore", "or", "-ore = -or"),
    ("are", "ate", "-are = -ate (verbs)"),
]


def cognate(italian: str, english: str) -> tuple[float, str | None]:
    """(similarity, rule) between an Italian lemma and an English gloss word.

    Similarity is the best Jaro score with or without a suffix rewrite; the
    rule is returned only when the rewrite is what made them match.
    """
    it, en = plain(italian), plain(english)
    base = jaro(it, en)
    best, rule = base, None
    for it_suf, en_suf, name in COGNATE_RULES:
        if it.endswith(plain(it_suf)):
            score = jaro(it[: -len(plain(it_suf))] + en_suf, en)
            if score > best + 0.02:
                best, rule = score, name
    return best, rule


def gives_away(english: str, italian: str, hint: str = "") -> bool:
    """True when a card's hint offers a look-alike of the Italian answer that its
    English doesn't ("priority", hint "precedence; right of way" → la precedenza).
    The English itself is always the most natural translation, look-alike or not
    (licence → la licenza): the user's choice."""
    it = plain(italian.lower())

    def alike(text):
        for word in re.findall(r"[a-zA-Z]+", plain(text.lower())):
            if len(word) < 4:
                continue
            common = len(os.path.commonprefix([word, it]))
            if (common >= 5 and common >= 0.6 * min(len(word), len(it))) or jaro(word, it) >= 0.85:
                return True
        return False

    return alike(hint) and not alike(english)


# ── Tokenising subtitle text ───────────────────────────────────────────────

TOKEN = re.compile(r"[a-zA-ZàèéìíòóùúÀÈÉÌÒÙ]+'?|[0-9]+", re.U)


def tokens(text: str) -> list[str]:
    """Words with elided prefixes split off: "c'è" → ["c'", "è"]."""
    return TOKEN.findall(text.replace("’", "'"))
