-- 2027-01-01, per Shruti: default scripts use <birthday child> / <client name>;
-- each party's pages fill in its own names (theme_content.fill_names).
UPDATE theme_content SET content = CAST(replace(replace(content::text, 'Pranvi', '<birthday child>'), 'Ekta', '<client name>') AS JSONB)
 WHERE key = 'under-the-sea' AND (content::text LIKE '%Pranvi%' OR content::text LIKE '%Ekta%');
UPDATE kit_docs SET body = replace(replace(body, 'Pranvi', '<birthday child>'), 'Ekta', '<client name>'),
       title = replace(title, 'Pranvi', '<birthday child>')
 WHERE theme_key = 'under-the-sea' AND (body LIKE '%Pranvi%' OR body LIKE '%Ekta%');
