-- research 10 -> 11 adds only the relation aliases `claims` and `claim`
-- for `proposes`: every reading made under the old string is valid under
-- the new one, so the stamps move as in 0076 instead of every document
-- becoming due again.
UPDATE documents
   SET meta = replace(replace(meta, '+research10+', '+research11+'),
              '+research10"', '+research11"')
 WHERE meta LIKE '%+research10%';
