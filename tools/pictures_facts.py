"""One-off data change (25 December 2026): words whose picture or fun fact belonged to
another meaning.

    python tools/pictures_facts.py       (then ./run.sh)

Needed again only after restoring a database backup from before that day. Safe to run
again: a word that no longer has the value found here is left alone.

REUSE   the word gets a picture that already exists and shows its meaning (nothing to draw)
REDRAW  the word gets an image key of its own; the next ./run.sh has it drawn, and the card
        keeps its old picture until then (metadata 'replaced_images', lexicon.shown_image)
FACTS   the word gets back the fact Claude wrote for it (from ai_cache), which another word
        with the same spelling had overwritten; the next ./run.sh fact-checks them
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from flashcards import db  # noqa: E402
from flashcards.runtime import writer_lock  # noqa: E402

# (word id, picture now, picture from now on)
REUSE = [
    (
        "16bec555687aed9f3e767cacab1139e2",
        "l'acqua",
        "il cesso",
    ),  # il water = toilet bowl: showed a glass of water
    ("26f08b035259138849712b409e11503f", "ci", "noi"),  # ci = us: showed a map pin (ci = there)
    (
        "5acd689a70f3a51de4202cc457f0387e",
        "familiare",
        "il parente",
    ),  # il/la familiare = relative: showed a familiar door (adjective)
    (
        "442b8bb4551e64d01d777df1ad5f4937",
        "proprio",
        "proprio/a/i/e",
    ),  # proprio = one's own: showed a tick (adverb: exactly)
    (
        "89a6d7532d647d94f664e67434f00576",
        "pure",
        "anche se",
    ),  # pure = even if, even though: showed a tick and a star (also)
    (
        "cc02e73e16c96dcb546a356a2c9894cf",
        "spesso",
        "spesso/a/i/e",
    ),  # spesso = thick: showed a calendar (often)
    (
        "8b5a41b6d64044019ee4c5a3f8ac51a5",
        "quadro",
        "quadrato/a/i/e",
    ),  # quadro = square: showed a painting (il quadro)
    (
        "3f006691b8f74e5a753357a7af50a551",
        "football",
        "il calcio",
    ),  # il football = soccer: showed American footballs
    ("2ac8ba0b809a0a364a6cc0317b8552ea", "tra", "fra"),  # tra = between: showed a hand drawing
    (
        "73a264b39f910a2c22146aad45d2dc6b",
        "retto",
        "dritto",
    ),  # retto = straight, upright: showed a right-angled triangle
    ("8fd3f197b7a78308d1e2936c15ad6235", "la feria", "la vacanza"),  # la feria = holiday: showed a funfair
    (
        "3dd76cb0822d81bbdbd0e9640b348cc3",
        "il grado",
        "gradi",
    ),  # il grado = degree: showed a graduation cap (la laurea)
    ("83364d4754e751687c1853ee60c50dde", "la regola", "regole"),  # la regola = rule: showed a ruler
    (
        "1bff66296fab33a6ad00f96007b8f9e2",
        "il secondo",
        "la seconda",
    ),  # il secondo = second: showed a main course
    (
        "a3294108f3b7cdac9033338f23668503",
        "mezzo",
        "la metà",
    ),  # mezzo = half: showed a bus (il mezzo = means of transport)
    (
        "ea3b3458ee90f3a12eb50e0f54525068",
        "corrente",
        "attuale",
    ),  # corrente = current: showed electric current
    (
        "ded2072969a7b7b695763a40c9a81c40",
        "appunto",
        "Appunto!",
    ),  # appunto = exactly, precisely: showed a sticky note (l'appunto)
    ("2ca868e694efe0949feec900e45d66a3", "Cavolo!", "Cazzo!"),  # cavolo = darn!, heck!: showed a cabbage
    ("b9c9dc6ea6a6ca4e2298576a4d528fc6", "cacchio", "Cazzo!"),  # il cacchio = heck: showed a vine shoot
    (
        "60c7c3932cd37f64e2f8d3a4c0c7deb6",
        "porco/a/chi/che",
        "Porco!",
    ),  # porco = damn, bloody (in curses): showed a pig
    (
        "4087dac36bd9b892454241d0ee664384",
        "scopata",
        "una scopata",
    ),  # la scopata = shag: showed a woman sweeping
    (
        "9a447f6968ddca5a9d633d87623296bf",
        "cazzo",
        "pene",
    ),  # il cazzo = dick: showed roosters (English 'cock')
    (
        "9b195b91d495d8603a29eddc95f45ad5",
        "il saldo",
        "i saldi",
    ),  # i saldi = sales: showed a rising chart (il saldo = balance)
    (
        "383faad08d4f333f9b3271ab5e3accb6",
        "mondiali",
        "mondiale/i",
    ),  # mondiale = world, worldwide: showed a football trophy (i Mondiali)
    (
        "4a40ab67e5d7c37bb8cc1f9e51d4c624",
        "la mensa",
        "mensa",
    ),  # la mensa = canteen: showed an unrecognisable box
    ("32cd3c4a23175c7beb7c26d628b5f52f", "molto", "molte"),  # molto = much, many: showed a suitcase
    ("9414f3d3fa714eced1747ccdb83b83ee", "molto", "molte"),  # molto = very, a lot: showed a suitcase
]
REDRAW = [
    ("f0b233d7886f3ffee7546141fbddb638", "su", "lex::su::adv"),  # su = up, upstairs: showed a box on a shelf
    (
        "8f5711229ab81c1774d791dcbb9762b5",
        "il personale",
        "lex::personale::adj",
    ),  # personale = personal, private: showed staff (il personale)
    (
        "ea53f172981fa3b753edc6790213e5e2",
        "isolato",
        "lex::isolato::adj",
    ),  # isolato = isolated: showed a city block (l'isolato)
    (
        "c9758dcc5a904ee1b5876a9c2b17d776",
        "rosa",
        "lex::rosa::noun",
    ),  # la rosa = rose: showed a pink circle (adjective)
    (
        "fa2a5bff3096e6902fe5beb4d581f970",
        "verso",
        "lex::verso::noun",
    ),  # il verso = verse, line of poetry: showed an arrow (towards)
    (
        "93a065bcbefb32b18ebe56cffac6310e",
        "ufficiale",
        "lex::ufficiale::adj",
    ),  # ufficiale = official: showed army officers (l'ufficiale)
    (
        "79e44042b297f4d800e7e31f0069158b",
        "come",
        "lex::come::adv",
    ),  # come = how: showed two matching puzzle pieces (as, like)
    (
        "3a4f206e824433497f0217fec505439c",
        "asta",
        "lex::asta::noun",
    ),  # l'asta = pole: showed an auction hammer
    ("f06bf4b8bebba543984f71478577f671", "boy", "lex::boy::noun"),  # il boy = bellboy: showed two boys
    (
        "224eca3e1ca22fa4e550056225c8b489",
        "la lingua",
        "lex::lingua::noun",
    ),  # la lingua = language: showed a tongue
    (
        "1b32166273a5830edda889e1716abe35",
        "spina",
        "lex::spina::noun",
    ),  # la spina = thorn: showed electric plugs
    (
        "148695d1379baf98182c594fd6a370f4",
        "la batteria",
        "lex::batteria::noun",
    ),  # la batteria = battery: showed a drum kit
    (
        "179ea097d9985fb2b49685d766824c73",
        "cancro",
        "lex::cancro::noun",
    ),  # il cancro = cancer: showed crabs (the star sign)
    (
        "6564a4ea2cd51e64ff44ae9a82a5f850",
        "costume",
        "lex::costume::noun",
    ),  # il costume = costume: showed a swimsuit
    (
        "58c57aa9ac80b2c5e5e8207051ade9b1",
        "il ferro",
        "lex::ferro::noun",
    ),  # il ferro = iron: showed a clothes iron
    (
        "118a931a1c2950d335f699bd75449ebd",
        "la pesca",
        "lex::pesca::noun",
    ),  # la pesca = peach: showed a fishing rod
    (
        "ba7ea07a4b4939898847898194f70731",
        "il tratto",
        "lex::tratto::noun",
    ),  # il tratto = feature, trait: showed a line (stroke)
    (
        "6a0453d63a499182ade61eddc0d48da1",
        "la volta",
        "lex::volta::noun",
    ),  # la volta = time: showed a clock (il tempo)
    (
        "cdf169a5fbb2bf2b749f84c2f4aea01a",
        "mobile",
        "lex::mobile::adj",
    ),  # mobile = movable: showed furniture (il mobile)
    (
        "b5266ca7fae92d9249733edd23d655d6",
        "alieno",
        "lex::alieno::adj",
    ),  # alieno = averse (to): showed a green alien
    ("81f012b6295780bd48cccb60e23c7819", "piatto", "lex::piatto::adj"),  # piatto = flat: showed a plate
    (
        "7ce38234e663d7bb35c72251e2ba622c",
        "accostare",
        "lex::accostare::verb",
    ),  # accostare = to pull over: showed two blocks moved together (to bring close)
    (
        "c83694f9fc5e3626aaa6c4dac9ce5436",
        "critico",
        "lex::critico::adj",
    ),  # critico = critical: showed an art critic (il critico)
    (
        "889d7801a86a17d15ace6db1239f7abb",
        "il fondo",
        "lex::fondo::noun",
    ),  # il fondo = bottom: showed a treasure chest (i fondi = funds)
]
# (word id, kind, confidence, fact)
FACTS = [
    # alcuno = any (in negative sentences)
    (
        "4f86fb640a7e2afc749de390c4d552e6",
        "etymology",
        0.85,
        "Comes from Latin aliquis unus, 'some one'. Its French cognate aucun went further and now means only 'none', just as this word means 'no/any' after a negative.",
    ),
    # l'alieno = alien
    (
        "694959dfb4c37126e92ed31bff02cf2c",
        "false_friend",
        0.85,
        "In English 'alien' can mean a foreigner, but the Italian noun means only a being from another world. As an adjective, 'alieno da' means averse to, as in alieno dalla violenza.",
    ),
    # cavolo = darn!, heck!
    (
        "2ca868e694efe0949feec900e45d66a3",
        "culture",
        0.85,
        "As a noun this means 'cabbage'. As an exclamation it is a polite stand-in for a much ruder word that sounds similar, a bit like saying 'fudge!' in English.",
    ),
    # come = as, like
    (
        "2818e49ff63493eeb23787e14789f967",
        "etymology",
        0.85,
        "Comes from Latin quomodo, 'in what way', literally 'by which manner'. The modus in it is the source of English 'mode'.",
    ),
    # come = how
    (
        "79e44042b297f4d800e7e31f0069158b",
        "etymology",
        0.8,
        "Comes from Late Latin quomodo et, built on quomodo, literally 'in what manner'. Over centuries of everyday speech, that long phrase was worn down to two syllables.",
    ),
    # isolato = isolated
    (
        "ea53f172981fa3b753edc6790213e5e2",
        "english_link",
        0.88,
        "From Latin insulatus, 'made into an island' (insula = island). English 'isolate', 'insulate' and 'peninsula' all share this root.",
    ),
    # malato = sick
    (
        "d854735378636d12b889140a9bf1c96f",
        "etymology",
        0.75,
        "Traced to Late Latin male habitus, meaning 'in a bad condition', literally 'badly kept'. The same idea of being badly off is behind malattia (illness).",
    ),
    # maledetto = damned
    (
        "1d28ffd2bff305dba5feca78c4f7c2d5",
        "english_link",
        0.9,
        "From Latin maledictus, 'spoken badly of'. Its opposite is benedetto, 'blessed', which is related to benediction.",
    ),
    # massimo = maximum
    (
        "1edd9f92e130a99fec75ca03c8874c88",
        "english_link",
        0.85,
        "From Latin maximus, the superlative of magnus 'great', the source of English maximum. It is also the common Italian first name Massimo, like the Roman name Maximus.",
    ),
    # matto = crazy
    (
        "ee174a08981fa9a8b380363e7eedbcd2",
        "etymology",
        0.85,
        "Comes from Late Latin mattus, 'drunk', which goes back to madere, 'to be wet, to be drunk'. Being crazy was first being sloshed.",
    ),
    # medico = medical
    (
        "ef0e0e27b2e64669c887e074ce736ba1",
        "etymology",
        0.75,
        "From Latin medicus, usually linked to mederi 'to heal'. That same verb is behind English 'remedy' (Latin remedium).",
    ),
    # il mezzo = means
    (
        "dbcda616adb2cb1c2b48dc2a597225db",
        "english_link",
        0.9,
        "From Latin medius, a cousin of English mid and middle. English borrowed it for music: a mezzo-soprano's voice sits in the middle, between soprano and contralto.",
    ),
    # minimo = minimal, smallest
    (
        "4d94f7d3c319727efa308c76ac4124b2",
        "etymology",
        0.85,
        "Latin minimus was an irregular superlative of parvus ('small'), just as English 'good' becomes 'best'. English took the word whole as 'minimum'.",
    ),
    # ora = now
    (
        "11f9bff342a32d353a421489d1e3dd83",
        "etymology",
        0.85,
        "From Latin hōrā, 'at the hour', the same word as the noun ora (hour). So 'now' is literally 'at this hour'. Spanish ahora and Portuguese agora come from the same root.",
    ),
    # il parere = opinion
    (
        "147af1434c02131ec1c2aecc7f08b5e6",
        "usage",
        0.85,
        "This is the verb parere, 'to seem', used as a noun. Your opinion is literally what something seems like to you.",
    ),
    # povero = poor
    (
        "2cd0fffc8281c6fdc8283bad5cbc98ba",
        "english_link",
        0.9,
        "From Latin pauperem, the same root behind English 'pauper' and 'poverty'.",
    ),
    # il principale = boss
    (
        "6c38e37062d7835485a55eeee003b7fb",
        "false_friend",
        0.85,
        "This is not a school principal; that is il preside or il dirigente scolastico. As an adjective it means main, as in la strada principale, the main road.",
    ),
    # pure = too, also
    (
        "24862dc95cc3d00ba428f59ba0d1aae9",
        "false_friend",
        0.95,
        "Not English 'pure' (that is puro). It means 'even' or 'also', or softens a command: Dimmi pure = Go ahead, tell me.",
    ),
    # il quadro = painting
    (
        "a22a3d101fef987752eb629b829b86ab",
        "etymology",
        0.85,
        "Comes from Latin quadrum 'a square', from quattuor 'four'. A picture was a square, framed thing. The same root gives a quadri (checked pattern) and quadri, the diamonds suit in cards.",
    ),
    # qualche = some
    (
        "dc8987491016cdf3e0769802b3997596",
        "usage",
        0.9,
        "It means 'some' or 'a few', yet the noun after it is always singular and so is the verb: qualche amico è venuto means some friends came.",
    ),
    # quanto = how much / how many
    (
        "f2b82e510961e6d17698d03eb0526523",
        "english_link",
        0.92,
        "From Latin quantus, 'how great, how much'. Its neuter form quantum gave English 'quantum', a fixed amount, as in quantum physics. 'Quantity' comes from the same root.",
    ),
    # rosa = pink
    (
        "4b354e7d08026f727ec5e5ad88acaec7",
        "culture",
        0.95,
        "The leader of the Giro d'Italia wears the maglia rosa, the pink jersey, because the sponsoring Gazzetta dello Sport is printed on pink paper.",
    ),
    # il saggio = essay
    (
        "273c16a4a89e5a7e4d6a554351c42582",
        "english_link",
        0.85,
        "In the sense 'essay', it comes from Late Latin exagium, 'a weighing, a test', the same source as English essay. It is unrelated to saggio 'wise'.",
    ),
    # salute = cheers!
    (
        "7f51ee01370b54fe2b3c417288235055",
        "false_friend",
        0.9,
        "False friend: this word does not mean a military salute (that is il saluto). It means 'health', so raising a glass and saying it is toasting someone's health.",
    ),
    # santo = holy
    (
        "a8df9e79c2e6449091499d76bd9a45cc",
        "usage",
        0.95,
        "Before a saint's name it changes shape: San Pietro, Santo Stefano (before s + consonant), Sant'Antonio (before a vowel), Santa Maria.",
    ),
    # solo = alone
    (
        "954181f4fb1c7650060a7cb9c7a5a805",
        "english_link",
        0.95,
        "English solo, a performance by one person, was borrowed directly from this Italian word, which comes from Latin solus, 'alone'.",
    ),
    # il tecnico = technician
    (
        "aed1779820485726ef4246e5a24c594c",
        "usage",
        0.85,
        "In Italian football reporting, il tecnico often means the team's coach or manager. The word goes back to Greek tékhnē, meaning skill or art, the same root as English 'technique'.",
    ),
    # troppo = too much, too many
    (
        "4eeb48b4c504623aa03763b958ca8f85",
        "culture",
        0.9,
        "Musicians know it from tempo markings such as allegro ma non troppo, meaning 'fast, but not too much'.",
    ),
    # tutto = all
    (
        "e57e8e6e4a604ccbc04708f35ad4e2f7",
        "english_link",
        0.85,
        "It appears in English 'tutti frutti', Italian for 'all fruits', and in music, where 'tutti' marks a passage for the whole orchestra.",
    ),
]


def apply(conn) -> None:
    with conn:
        done = {"reuse": 0, "redraw": 0, "facts": 0}
        replaced = json.loads(
            (conn.execute("SELECT value FROM metadata WHERE key='replaced_images'").fetchone() or ["{}"])[0]
        )
        for what, rows in (("reuse", REUSE), ("redraw", REDRAW)):
            for lid, old, new in rows:
                changed = conn.execute(
                    "UPDATE lexemes SET image_key=? WHERE id=? AND image_key=?", (new, lid, old)
                ).rowcount
                done[what] += changed
                if changed and what == "redraw":
                    replaced[new] = old
        conn.execute(
            "INSERT OR REPLACE INTO metadata VALUES('replaced_images',?)",
            (json.dumps(replaced, ensure_ascii=False, sort_keys=True),),
        )
        for lid, kind, confidence, fact in FACTS:
            corrected = conn.execute(
                "SELECT 1 FROM overrides WHERE lexeme_id=? AND field='fact'", (lid,)
            ).fetchone()
            if not corrected and conn.execute("SELECT 1 FROM lexemes WHERE id=?", (lid,)).fetchone():
                done["facts"] += conn.execute(
                    "INSERT OR IGNORE INTO word_facts(word,has_fact,kind,fact,confidence,model) VALUES(?,1,?,?,?,'claude:opus')",
                    (lid, kind, fact, confidence),
                ).rowcount
        conn.execute("DELETE FROM metadata WHERE key='notes_generation'")
    print("pictures and facts:", done, f"of {len(REUSE)}, {len(REDRAW)}, {len(FACTS)}")


if __name__ == "__main__":
    with writer_lock():
        apply(db.connect())
