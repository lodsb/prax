-- music 2 -> 3 adds the type `jins` and the relation `has_jins`, and
-- widens `specializes` to ajnas: every reading made under the old string
-- is valid under the new one, so the stamps move as in 0075 instead of
-- every document becoming due again.
UPDATE documents
   SET meta = replace(replace(meta, '+music2+', '+music3+'),
              '+music2"', '+music3"')
 WHERE meta LIKE '%+music2%';
