-- READ-ONLY. Lists stored text that contains Devanagari or a common Hinglish word.
-- Changes nothing. Run by hand in the production console; review the output, do not "fix" it here.
-- Output: one NOTICE per (table, column) with the matching row count and up to 3 samples.
DO $$
DECLARE
    c        record;
    n        bigint;
    samples  text;
    pattern  text := '[ऀ-ॿ]|\m(nahi|nahin|hai|hain|hoga|kripya|karein|kare|karna|kya|kyun|kaise|aap|aapka|abhi|yahan|wala|wale|bhi|bahut|thoda|sahi|galat|jaldi|dobara|phir|lekin|isliye|matlab|bhejo|milega|gaya|gayi|liya|diya|kiya|raha|rahi|hua|wapas|naya|pehle|baad|saath|liye|chahiye|zaroori|paisa|bhugtan|kharid|bikri|grahak|maal|hisab|shukriya|dhanyavaad|swagat|galti|safal|jankari|sampark|khata|jodo|hatao|badlo|dikhao|shuru|khatam|poora|baaki|jodne|dikhega|sakta|sakte|mein|kaam|naam)\M';
BEGIN
    FOR c IN
        SELECT table_name, column_name
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND data_type IN ('text', 'character varying', 'json', 'jsonb')
          AND table_name <> 'alembic_version'
        ORDER BY table_name, column_name
    LOOP
        EXECUTE format('SELECT count(*) FROM %I WHERE %I::text ~* $1', c.table_name, c.column_name)
            INTO n USING pattern;
        IF n > 0 THEN
            EXECUTE format('SELECT string_agg(left(v, 80), '' | '') FROM (SELECT %I::text AS v FROM %I WHERE %I::text ~* $1 LIMIT 3) s',
                           c.column_name, c.table_name, c.column_name)
                INTO samples USING pattern;
            RAISE NOTICE '%.% : % rows : %', c.table_name, c.column_name, n, samples;
        END IF;
    END LOOP;
END $$;
