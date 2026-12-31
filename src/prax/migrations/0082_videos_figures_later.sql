-- A video's pictures are read behind all other work (store.LATER,
-- 2026-12-31): the requests waiting already are put there too. One a
-- person or a pass asked for keeps its place.
UPDATE readings SET asked_by = 'later'
 WHERE state = 'requested' AND extractor = 'figures' AND asked_by = 'door'
   AND doc_id IN (SELECT id FROM documents
                   WHERE json_extract(meta, '$.video') IS NOT NULL);
