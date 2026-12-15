from sqlalchemy import text

EXPANDED = (
    text("""
        SELECT owner, id, wait_kind, admission_wake, unscheduled,
               CASE WHEN wait_kind = 'admission'
                     AND pg_catalog.pg_column_size(stored) <= 1024
                     AND (pg_catalog.pg_column_compression(stored) IS NULL
                          OR pg_catalog.pg_column_compression(stored)
                              IN ('pglz', 'lz4'))
                    THEN pg_catalog.jsonb_set_lax(
                        stored, ARRAY[]::text[], NULL::jsonb, false, 'return_target'
                    ) END AS expanded
        FROM reason_candidates
    """)
    .columns()
    .cte("expanded_reasons")
    .prefix_with("MATERIALIZED")
)

BOUNDED = (
    text("""
        SELECT owner, id, wait_kind, admission_wake, unscheduled,
               CASE WHEN pg_catalog.pg_column_size(expanded) <= 1024
                    THEN expanded END AS r
        FROM expanded_reasons
    """)
    .columns()
    .cte("bounded_reasons")
    .prefix_with("MATERIALIZED")
)

REASONS = text("""
    SELECT owner, id, wait_kind, admission_wake, unscheduled,
           CASE WHEN pg_catalog.jsonb_typeof(r) = 'object'
                 AND v = 1 AND pg_catalog.scale(v) = 0
                 AND pg_catalog.jsonb_typeof(r->'observed_at') = 'string'
                THEN CASE r->'kind'
        WHEN '"execution_recovery"'::jsonb THEN
            CASE WHEN r - ARRAY['version','kind','observed_at','blockers']
                          = '{}'::jsonb
                  AND pg_catalog.jsonb_typeof(b) = 'object'
                  AND pg_catalog.jsonb_typeof(ids) = 'array' THEN
                CASE WHEN b - ARRAY['count','ids','truncated'] = '{}'::jsonb
                      AND n BETWEEN 1 AND 9223372036854775807
                      AND pg_catalog.scale(n) = 0
                      AND b->'truncated' = pg_catalog.to_jsonb(n > 20)
                      AND pg_catalog.jsonb_array_length(ids) = LEAST(n,20) THEN
                    CASE WHEN NOT EXISTS (
                        SELECT 1
                        FROM pg_catalog.jsonb_array_elements(ids)
                             WITH ORDINALITY AS sample(value, pos)
                        WHERE CASE WHEN pg_catalog.jsonb_typeof(value) = 'string'
                            THEN (value #>> '{}') COLLATE "C"
                                 !~ '^[0-7][0-9A-HJKMNP-TV-Z]{25}$'
                              OR (pos > 1 AND CASE WHEN
                                  pg_catalog.jsonb_typeof(ids->(pos::int - 2))
                                      = 'string'
                                  THEN (value #>> '{}') COLLATE "C"
                                       <= ids->>(pos::int - 2)
                                  ELSE true END)
                            ELSE true END
                    ) THEN ARRAY[r->>'observed_at','execution_recovery',NULL,NULL]
                    END
                END
            END
        WHEN '"concurrency_limit"'::jsonb THEN
            CASE WHEN r - ARRAY['version','kind','observed_at','scope',
                                'limit_name','limit','used','source_graph_version_id']
                          = '{}'::jsonb
                  AND pg_catalog.jsonb_typeof(s) = 'object'
                  AND pg_catalog.jsonb_typeof(s->'kind') = 'string'
                  AND pg_catalog.jsonb_typeof(r->'limit_name') = 'string'
                  AND cap BETWEEN 1 AND used
                  AND used <= 9223372036854775807
                  AND pg_catalog.scale(cap) = 0 AND pg_catalog.scale(used) = 0 THEN
                CASE WHEN s - ARRAY['kind','id'] = '{}'::jsonb
                      AND CASE WHEN s->>'kind' = 'graph' THEN
                          CASE WHEN pg_catalog.jsonb_typeof(
                                    r->'source_graph_version_id') = 'string'
                               THEN (r->>'source_graph_version_id') COLLATE "C"
                                    ~ '^[0-7][0-9A-HJKMNP-TV-Z]{25}$' END
                          ELSE r->'source_graph_version_id' = 'null'::jsonb END
                      AND CASE WHEN s->>'kind' = 'global'
                               THEN s->'id' = 'null'::jsonb
                               WHEN pg_catalog.jsonb_typeof(s->'id') = 'string'
                               THEN s->>'kind' IN ('namespace','graph')
                                    OR (s->>'kind' = 'runtime'
                                        AND (s->>'id') COLLATE "C" ~ '^[!-~]{1,255}$')
                          END
                     THEN ARRAY[r->>'observed_at',s->>'kind',r->>'limit_name',
                             CASE WHEN s->>'kind' IN ('namespace','graph')
                                  THEN s->>'id' END]
                END
            END
        END END
    FROM bounded_reasons
    CROSS JOIN LATERAL (
        SELECT r->'scope' AS s, r->'blockers' AS b,
               r->'blockers'->'ids' AS ids,
               CASE WHEN pg_catalog.jsonb_typeof(r->'version') = 'number'
                    THEN (r->'version')::numeric END AS v,
               CASE WHEN pg_catalog.jsonb_typeof(r->'limit') = 'number'
                    THEN (r->'limit')::numeric END AS cap,
               CASE WHEN pg_catalog.jsonb_typeof(r->'used') = 'number'
                    THEN (r->'used')::numeric END AS used,
               CASE WHEN pg_catalog.jsonb_typeof(r->'blockers'->'count') = 'number'
                    THEN (r->'blockers'->'count')::numeric END AS n
    ) AS fields
""").columns()
