-- Export the rpt view structure (no business data) for the BI assistant catalog.
-- Run in SSMS / Azure Data Studio against the MIS database, save the grid as CSV
-- (with headers) to: db/metadata/rpt_metadata.csv
-- Then:  uv run bi-mcp import-metadata db/metadata/rpt_metadata.csv

SELECT
    c.TABLE_SCHEMA      AS table_schema,
    c.TABLE_NAME        AS view_name,
    c.ORDINAL_POSITION  AS ordinal_position,
    c.COLUMN_NAME       AS column_name,
    c.DATA_TYPE +
        CASE
            WHEN c.DATA_TYPE IN ('varchar','nvarchar','char','nchar','varbinary','binary')
                THEN '(' + CASE WHEN c.CHARACTER_MAXIMUM_LENGTH = -1 THEN 'max'
                                ELSE CAST(c.CHARACTER_MAXIMUM_LENGTH AS varchar(10)) END + ')'
            WHEN c.DATA_TYPE IN ('decimal','numeric')
                THEN '(' + CAST(c.NUMERIC_PRECISION AS varchar(10)) + ',' + CAST(c.NUMERIC_SCALE AS varchar(10)) + ')'
            ELSE ''
        END             AS data_type,
    c.IS_NULLABLE       AS is_nullable
FROM INFORMATION_SCHEMA.COLUMNS c
JOIN INFORMATION_SCHEMA.VIEWS  v
  ON v.TABLE_SCHEMA = c.TABLE_SCHEMA AND v.TABLE_NAME = c.TABLE_NAME
WHERE c.TABLE_SCHEMA = 'rpt'
ORDER BY c.TABLE_NAME, c.ORDINAL_POSITION;
