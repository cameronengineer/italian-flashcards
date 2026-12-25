# Frequency Dictionary Data

`subtlex-it.cleaned.csv` — a SUBTLEX-IT frequency list, post-processed with
an AI pass to correct mis-tagged parts of speech, malformed lemmas, and a
handful of bad translations in the original distribution.

The file is consumed by the `subtlex` list in `lists.toml`. The pipeline
walks the rows in `id` order, takes the top `verb_limit` lemmas tagged
`dom_pos=VER`, `noun_limit` tagged `NOM`, `adjective_limit` tagged `ADJ` and
`adverb_limit` tagged `ADV`, and
resolves them into the shared lexicon. Its wordform and dominant-lemma columns
also supply the subtitle lemmatizer. Those dominant labels are corpus-wide
guesses; they do not establish a token's meaning in an individual film line.
The current CSV does not record the earlier AI correction pass as a per-row
patch history, so retain the file and its hash when reproducing a run.

Hand corrections made since (only `dom_pos` / `dom_lemma`; rows are never
deleted, because the subtitle lemmatizer reads every row and the row order is
the frequency rank):

| Wordform(s) | Was | Now | Why |
|---|---|---|---|
| qual | ADJ qual | PRO quale | short form of the pronoun quale |
| pur, ben, ancor, or, mal | pur, ben, ancor, or, mal | pure, bene, ancora, ora, male | short forms of words already in the list |
| baby | ADJ baby | FW baby | English, as in "ciao baby" |
| falla | VER fallare | VER fare | fa' + la ("falla finita", "falla entrare") |
| accorge | VER accorgere | VER accorgersi | used only as accorgersi |
| imbattuto | VER imbattere | VER imbattersi | used only as imbattersi |
| arrabbiare, arrabbi, arrabbia | VER arrabbiare | VER arrabbiarsi | the everyday verb is arrabbiarsi |
| fidare, fido, fidi, fida, fidarmi, … | VER fidare | VER fidarsi | the everyday verb is fidarsi (di qualcuno), which already had cards |
| ripensarci | VER ripensarsi | VER ripensarci | Italians say ci ho ripensato; ripensarsi is archaic |
| arrendo, arrendi | VER arrendere | VER arrendersi | the everyday verb is arrendersi |
| Merlino | NOM merlino | NPR merlino | the name Merlin |
| gii | VER gire | NPR gii | not a word in use |
| risiamo | VER riessere | VER essere | ri- + siamo ("ci risiamo") |
| affar | VER affarsi | NOM affare | short form of affare ("un affar serio") |
| addice | VER addire | NPR addice | only the literary set phrase "si addice", not a verb to learn |
| retro | ADJ retro | NOM retro | "sul retro" (the back); the style is spelled retrò |
| incazzare | VER incazzare | VER incazzarsi | the everyday verb is incazzarsi |

How a few other words are shown (un po', incinta, granché, le mutande, and
the article on loanwords such as lo show) is set as human edits in
`lexicon/lexemes.jsonl`, not here.

## Source

The underlying data comes from the SUBTLEX-IT project:

- Files: https://osf.io/zg7sc/files/osfstorage
- Project overview: https://osf.io/zg7sc/overview

See the original distribution for citation information and usage terms.

## Licence

SUBTLEX-IT is released under the Creative Commons Attribution-NonCommercial-ShareAlike
licence (CC BY-NC-SA). `subtlex-it.cleaned.csv` is a derivative of it and is shared
under the same licence, for non-commercial use, with attribution to the SUBTLEX-IT
authors (Crepaldi et al.).
