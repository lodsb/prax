"""The music pack (docs/packs.md): knowledge, and the notation step.

Two modules: music (theory, jazz harmony, orchestration, works) and sound
(kinds of effect and synthesis, what is heard and why, studio practice).
Both are ``opt_in``: a document is read against them only when its domain
set names music or sound, so a document with no set is read as before (its
prompt would otherwise be some 80% longer, and its reading due again)."""

from __future__ import annotations

from prax.packs.base import ChunkMark, Pack

MANIFEST = Pack(
    name="music",
    ontology=("music.yaml", "sound.yaml"),
    rules="rules.yaml",
    lexicon="lexicon.yaml",
    # a figure of notation read into MusicXML (plan item AZ 2): homr, with
    # copisteria where homr finds no staff and as the second reader
    # (Audiveris on a host without it), on a host that names the pack
    chunk_marks={"notation": ChunkMark("figure", "ref")},
    passes={
        "melodies": "prax.packs.music.tunes:backfill",
        "pieces": "prax.packs.music.pieces:backfill",
    },
    steps={"notation": "prax.packs.music.notation"},
    watched=("notation",),
    settings="music",
    setting_keys=("homr", "copisteria", "audiveris", "timeout_s"),
)
