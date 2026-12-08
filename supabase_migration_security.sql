-- =====================================================================
-- VeriFace AI • Supabase Security Hardening & Isolated Schema Setup
-- Run sections Step A & B in Supabase SQL Editor BEFORE Django migrate.
-- Run Step C AFTER python manage.py migrate --noinput.
-- =====================================================================

-- =====================================================================
-- STEP A: Lock down the 4 legacy Supabase REST tables immediately
-- =====================================================================
DO $$
DECLARE
    tbl text;
    pol record;
    legacy_tables text[] := ARRAY[
        'profiles',
        'student_classes',
        'subjects',
        'attendance_logs'
    ];
BEGIN
    FOREACH tbl IN ARRAY legacy_tables LOOP
        IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = tbl) THEN
            EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY;', tbl);
            FOR pol IN
                SELECT policyname FROM pg_policies
                WHERE schemaname = 'public' AND tablename = tbl
            LOOP
                EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I;', pol.policyname, tbl);
            END LOOP;
            EXECUTE format('REVOKE ALL ON TABLE public.%I FROM anon;', tbl);
            EXECUTE format('REVOKE ALL ON TABLE public.%I FROM authenticated;', tbl);
            EXECUTE format('GRANT ALL ON TABLE public.%I TO postgres;', tbl);
            EXECUTE format('GRANT ALL ON TABLE public.%I TO service_role;', tbl);
        END IF;
    END LOOP;
END $$;

-- =====================================================================
-- STEP B: Create isolated schema 'django_app' & dedicated role
-- Replace REPLACE_WITH_STRONG_PASSWORD before running!
-- =====================================================================
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'django_app_user') THEN
        CREATE ROLE django_app_user WITH
            LOGIN
            PASSWORD 'REPLACE_WITH_STRONG_PASSWORD'
            NOSUPERUSER
            NOCREATEDB
            NOCREATEROLE
            NOINHERIT;
    END IF;
END $$;

GRANT django_app_user TO postgres;
CREATE SCHEMA IF NOT EXISTS django_app AUTHORIZATION django_app_user;
ALTER ROLE django_app_user SET search_path TO django_app;

GRANT USAGE, CREATE ON SCHEMA django_app TO django_app_user;
REVOKE ALL ON SCHEMA django_app FROM anon, authenticated, public;

-- =====================================================================
-- STEP C: Run AFTER `python manage.py migrate --noinput`
-- Enables RLS and revokes anon/authenticated on all Django tables
-- AND locks down any leftover legacy tables in 'public' schema.
-- =====================================================================
DO $$
DECLARE
    tbl text;
    pol record;
BEGIN
    FOR tbl IN
        SELECT tablename
        FROM pg_tables
        WHERE schemaname = 'django_app'
    LOOP
        EXECUTE format('ALTER TABLE django_app.%I ENABLE ROW LEVEL SECURITY;', tbl);
        FOR pol IN
            SELECT policyname FROM pg_policies
            WHERE schemaname = 'django_app' AND tablename = tbl
        LOOP
            EXECUTE format('DROP POLICY IF EXISTS %I ON django_app.%I;', pol.policyname, tbl);
        END LOOP;
        EXECUTE format('REVOKE ALL ON TABLE django_app.%I FROM anon, authenticated;', tbl);
        EXECUTE format('GRANT ALL ON TABLE django_app.%I TO django_app_user;', tbl);
    END LOOP;

    FOR tbl IN
        SELECT tablename
        FROM pg_tables
        WHERE schemaname = 'public'
    LOOP
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY;', tbl);
        FOR pol IN
            SELECT policyname FROM pg_policies
            WHERE schemaname = 'public' AND tablename = tbl
        LOOP
            EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I;', pol.policyname, tbl);
        END LOOP;
        EXECUTE format('REVOKE ALL ON TABLE public.%I FROM anon, authenticated;', tbl);
        EXECUTE format('GRANT ALL ON TABLE public.%I TO postgres, service_role;', tbl);
    END LOOP;
END $$;
