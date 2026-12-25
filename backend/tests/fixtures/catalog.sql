SELECT 'col '||c.relname||'.'||a.attname||' '||format_type(a.atttypid,a.atttypmod)||' nn='||a.attnotnull||' def='||coalesce(pg_get_expr(d.adbin,d.adrelid),'') FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped LEFT JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum WHERE n.nspname='public' AND c.relkind='r'
UNION ALL SELECT 'con '||conrelid::regclass||' '||conname||' '||pg_get_constraintdef(oid) FROM pg_constraint WHERE connamespace='public'::regnamespace AND contype<>'n'
UNION ALL SELECT 'idx '||indexdef FROM pg_indexes WHERE schemaname='public'
UNION ALL SELECT 'pol '||tablename||' '||policyname||' '||cmd||' '||roles::text||' '||coalesce(qual,'')||' '||coalesce(with_check,'') FROM pg_policies WHERE schemaname='public'
UNION ALL SELECT 'rls '||relname||' '||relrowsecurity||' '||relforcerowsecurity FROM pg_class WHERE relnamespace='public'::regnamespace AND relkind='r'
UNION ALL SELECT 'fun '||p.oid::regprocedure||' '||md5(prosrc)||' '||prosecdef||' '||coalesce((SELECT string_agg(x::text,',' ORDER BY x::text) FROM unnest(proacl) x),'') FROM pg_proc p WHERE pronamespace='public'::regnamespace
UNION ALL SELECT 'trg '||pg_get_triggerdef(oid) FROM pg_trigger WHERE NOT tgisinternal
UNION ALL SELECT 'acl '||relname||' '||(SELECT string_agg(x::text,',' ORDER BY x::text) FROM unnest(relacl) x) FROM pg_class WHERE relnamespace='public'::regnamespace AND relkind IN ('r','S') AND relacl IS NOT NULL
UNION ALL SELECT 'cac '||attrelid::regclass||'.'||attname||' '||(SELECT string_agg(x::text,',' ORDER BY x::text) FROM unnest(attacl) x) FROM pg_attribute JOIN pg_class c ON c.oid=attrelid WHERE relnamespace='public'::regnamespace AND attacl IS NOT NULL AND NOT attisdropped
ORDER BY 1;
