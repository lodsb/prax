-- music 3 -> 4 renames the type `jins` to `scale_segment` and the relation
-- `has_jins` to `has_scale_segment` (jins is one tradition's word for it,
-- now an alias beside cesni, tetrachord and dang). A type is a column of
-- the entity and of the queued items, changed in place. An edge's fact
-- does not change (migration 35), so a live `has_jins` edge is ended and
-- stated again under the new name with its source, quote, place, world
-- dates and run, and its ending says which edge restates it
-- (edge_endings.restated_as), as a repair's does. The restated edge keeps
-- the ontology stamp it was written under, as 0012's renamed edges did.
-- What was read under music 3 holds under music 4, so the stamps move.
UPDATE entities SET type = 'scale_segment' WHERE type = 'jins';
UPDATE entity_candidates SET type = 'scale_segment' WHERE type = 'jins';
UPDATE foreign_entities SET type = 'scale_segment' WHERE type = 'jins';
UPDATE review_queue SET src_type = 'scale_segment' WHERE src_type = 'jins';
UPDATE review_queue SET dst_type = 'scale_segment' WHERE dst_type = 'jins';
UPDATE review_queue SET rel = 'has_scale_segment' WHERE rel = 'has_jins';
UPDATE edge_conflicts SET rel = 'has_scale_segment' WHERE rel = 'has_jins';

INSERT INTO edges (src, dst, rel, confidence, weight, source_doc,
                   ontology_version, valid_from, evidence, producer, run,
                   world_from, world_from_precision, world_to,
                   world_to_precision, evidence_start, evidence_end,
                   evidence_text_hash, evidence_looked)
SELECT src, dst, 'has_scale_segment', confidence, weight, source_doc,
       ontology_version, strftime('%Y-%m-%dT%H:%M:%SZ','now'), evidence,
       producer, run, world_from, world_from_precision, world_to,
       world_to_precision, evidence_start, evidence_end,
       evidence_text_hash, evidence_looked
  FROM edges
 WHERE rel = 'has_jins' AND valid_to IS NULL;

INSERT INTO edge_endings (edge_id, run, ended_at, restated_as)
SELECT o.id, 'migration-0079', strftime('%Y-%m-%dT%H:%M:%SZ','now'), n.id
  FROM edges o
  JOIN edges n
    ON n.rel = 'has_scale_segment' AND n.src = o.src AND n.dst = o.dst
   AND n.source_doc IS o.source_doc AND n.evidence IS o.evidence
   AND n.run IS o.run AND n.valid_to IS NULL
 WHERE o.rel = 'has_jins' AND o.valid_to IS NULL;

UPDATE edges SET valid_to = strftime('%Y-%m-%dT%H:%M:%SZ','now')
 WHERE rel = 'has_jins' AND valid_to IS NULL;

UPDATE documents
   SET meta = replace(replace(meta, '+music3+', '+music4+'),
              '+music3"', '+music4"')
 WHERE meta LIKE '%+music3%';
