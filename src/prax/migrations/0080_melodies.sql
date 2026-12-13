-- The melodies of the figures the music pack's notation step has read
-- (plan item AZ 3, prax.packs.music.melody and .tunes): a figure's top
-- line as steps, and the steps as words a full-text index of its own
-- searches, so a tune is found in any key and at any speed. Keyed by the
-- figure's ref, the sha256 of its picture, not by a chunk: a chunk is
-- disposable, and a ref names the same picture in every document and
-- after every rechunk. `xml` is the reading's MusicXML in the archive,
-- `steps` what the alignment reads, `version` the words' (melody.VERSION).
-- The words stay out of chunks_fts, so a plain search never meets them.
CREATE TABLE melodies (
    id         INTEGER PRIMARY KEY,
    ref        TEXT NOT NULL UNIQUE,
    xml        TEXT NOT NULL,
    steps      TEXT NOT NULL,
    words      TEXT NOT NULL,
    version    TEXT NOT NULL,
    indexed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE VIRTUAL TABLE melodies_fts USING fts5(
    words,
    content='melodies',
    content_rowid='id'
);

CREATE TRIGGER melodies_ai AFTER INSERT ON melodies BEGIN
    INSERT INTO melodies_fts(rowid, words) VALUES (new.id, new.words);
END;
CREATE TRIGGER melodies_ad AFTER DELETE ON melodies BEGIN
    INSERT INTO melodies_fts(melodies_fts, rowid, words)
        VALUES ('delete', old.id, old.words);
END;
CREATE TRIGGER melodies_au AFTER UPDATE OF words ON melodies BEGIN
    INSERT INTO melodies_fts(melodies_fts, rowid, words)
        VALUES ('delete', old.id, old.words);
    INSERT INTO melodies_fts(rowid, words) VALUES (new.id, new.words);
END;
