#!/usr/bin/env python3
import os
import sys
import shutil
import subprocess
from pathlib import Path

import psycopg
from psycopg import connect


def main():
    if len(sys.argv) != 3:
        print(f"Usage: {sys.argv[0]} ORIGINAL_DIR CLONE_DIR", file=sys.stderr)
        sys.exit(1)

    original_dir = sys.argv[1]
    clone_dir = sys.argv[2]

    os.makedirs(clone_dir, exist_ok=True)

    backup_label_path = Path(clone_dir) / "backup_label"
    backup_label_path.write_text("""pg_clone.sh is not finished!
Removing this file and starting PG
will implicitly accept data corruption,
as the recovery will not run through
enough WAL to make things consistent.
""")

    conn = connect("dbname=postgres")
    conn.autocommit = True

    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_create_physical_replication_slot('pg_clone', TRUE)")
            cur.fetchone()

            cur.execute("SELECT pg_backup_start('pg_clone', TRUE)")
            start_lsn = cur.fetchone()[0]
            print(start_lsn)

        shutil.copytree(original_dir, clone_dir, copy_function=shutil.copy2, dirs_exist_ok=True)

        standby_signal = Path(clone_dir) / "standby.signal"
        standby_signal.touch()

        with conn.cursor() as cur:
            cur.execute("SELECT * FROM pg_backup_stop(FALSE)")
            result = cur.fetchone()
            end_lsn = result[0]
            labelfile = result[1]
            spcmapfile = result[2]
            print(end_lsn)

        backup_label_path.write_bytes(labelfile.encode() if isinstance(labelfile, str) else labelfile)

        tablespace_map_path = Path(clone_dir) / "tablespace_map"
        if spcmapfile is not None:
            tablespace_map_path.write_bytes(spcmapfile.encode() if isinstance(spcmapfile, str) else spcmapfile)

        with conn.cursor() as cur:
            cur.execute("SELECT pg_walfile_name(%s)", (end_lsn,))
            end_walfile = cur.fetchone()[0]
            print(end_walfile)

            cur.execute("SELECT pg_replication_slot_advance('pg_clone', %s)", (start_lsn,))
            cur.fetchone()

        pg_wal_path = Path(clone_dir) / "pg_wal"
        if pg_wal_path.exists():
            shutil.rmtree(pg_wal_path)
        pg_wal_path.mkdir()

        result = subprocess.run(
            [
                "/usr/pgsql-18/bin/pg_receivewal",
                "-v",
                "-D", str(pg_wal_path) + "/",
                "-S", "pg_clone",
                "-E", str(end_lsn),
                "-s", "1"
            ],
            capture_output=True,
            text=True
        )
        if result.returncode != 0:
            print(f"pg_receivewal failed: {result.stderr}", file=sys.stderr)
            sys.exit(1)

        partial_wal = pg_wal_path / f"{end_walfile}.partial"
        if partial_wal.exists():
            final_wal = pg_wal_path / end_walfile
            partial_wal.rename(final_wal)

        postmaster_pid = Path(clone_dir) / "postmaster.pid"
        if postmaster_pid.exists():
            postmaster_pid.unlink()

    finally:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_drop_replication_slot('pg_clone')")
        conn.close()


if __name__ == "__main__":
    main()