-- Cafes onboarded after 20261110_desk_console_assignment.sql have no desk_assignment_guard
-- trigger, so desk bookings on linked consoles fail with "Apply the console-assignment
-- migration for this cafe". Adds the trigger only where it is missing. Safe to re-run.
DO $$ DECLARE t record; BEGIN
 IF to_regprocedure('desk_guard_assignment()') IS NULL THEN
   RAISE EXCEPTION 'Run 20261110_desk_console_assignment.sql first';
 END IF;
 FOR t IN SELECT c.relname AS tablename FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
          WHERE n.nspname=current_schema() AND c.relkind='r' AND c.relname ~ '^vendor_[0-9]+_dashboard$'
            AND NOT EXISTS (SELECT 1 FROM pg_trigger g WHERE g.tgrelid=c.oid AND g.tgname='desk_assignment_guard') LOOP
   EXECUTE format('CREATE TRIGGER desk_assignment_guard BEFORE INSERT OR UPDATE ON %I FOR EACH ROW EXECUTE FUNCTION desk_guard_assignment()',t.tablename);
 END LOOP;
END $$;
