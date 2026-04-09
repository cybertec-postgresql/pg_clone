#!/usr/bin/env python3
import logging
import os
import sys
import shutil
import subprocess
from pathlib import Path

import psycopg
from psycopg import connect

logging.basicConfig(level=logging.DEBUG, format='%(message)s')
logger = logging.getLogger(__name__)


def main():
    if len(sys.argv) != 3:
        print(f"Usage: {sys.argv[0]} ORIGINAL_DIR CLONE_DIR", file=sys.stderr)
        sys.exit(1)

    original_dir = Path(sys.argv[1])
    clone_dir = Path(sys.argv[2])

    if clone_dir.exists() and any(clone_dir.iterdir()):
        print(f"Error: clone directory {clone_dir} already exists and is not empty", file=sys.stderr)
        sys.exit(1)

    logger.info(f"Creating clone directory: {clone_dir}")
    os.makedirs(clone_dir, exist_ok=True)

    logger.info(f"FILE: write {(clone_dir / 'backup_label')}")
    (clone_dir / "backup_label").write_text("""pg_clone.sh is not finished!
Removing this file and starting PG
will implicitly accept data corruption,
as the recovery will not run through
enough WAL to make things consistent.
""")

    try:
        conn = connect("dbname=postgres")
    except psycopg.OperationalError as e:
        print(f"Error: could not connect to database: {e}", file=sys.stderr)
        sys.exit(1)

    conn.autocommit = True

    try:
        with conn.cursor() as cur:
            logger.info("DB: SELECT pg_create_physical_replication_slot('pg_clone', TRUE)")
            cur.execute("SELECT pg_create_physical_replication_slot('pg_clone', TRUE)")
            cur.fetchone()

            logger.info("DB: SELECT pg_backup_start('pg_clone', TRUE)")
            cur.execute("SELECT pg_backup_start('pg_clone', TRUE)")
            start_lsn = cur.fetchone()[0]
            print(start_lsn)

        logger.info(f"Copying {original_dir} to {clone_dir}")
        shutil.copytree(original_dir, clone_dir, copy_function=shutil.copy2, dirs_exist_ok=True)

        standby_signal = Path(clone_dir) / "standby.signal"
        logger.info(f"FILE: touch {standby_signal}")
        standby_signal.touch()

        with conn.cursor() as cur:
            logger.info("DB: SELECT * FROM pg_backup_stop(FALSE)")
            cur.execute("SELECT * FROM pg_backup_stop(FALSE)")
            result = cur.fetchone()
            end_lsn = result[0]
            labelfile = result[1]
            spcmapfile = result[2]
            print(end_lsn)

        logger.info(f"FILE: write {(clone_dir / 'backup_label')}")
        (clone_dir / "backup_label").write_text(labelfile)

        tablespace_map_path = clone_dir / "tablespace_map"
        if spcmapfile is not None:
            logger.info(f"FILE: write {tablespace_map_path}")
            tablespace_map_path.write_bytes(spcmapfile.encode() if isinstance(spcmapfile, str) else spcmapfile)

        with conn.cursor() as cur:
            logger.info(f"DB: SELECT pg_walfile_name({end_lsn!r})")
            cur.execute("SELECT pg_walfile_name(%s)", (end_lsn,))
            end_walfile = cur.fetchone()[0]
            print(end_walfile)

            logger.info(f"DB: SELECT pg_replication_slot_advance('pg_clone', {start_lsn!r})")
            cur.execute("SELECT pg_replication_slot_advance('pg_clone', %s)", (start_lsn,))
            cur.fetchone()

        pg_wal_path = clone_dir / "pg_wal"
        if pg_wal_path.exists():
            logger.info(f"FILE: delete {pg_wal_path}")
            shutil.rmtree(pg_wal_path)
        logger.info(f"FILE: mkdir {pg_wal_path}")
        pg_wal_path.mkdir()

        logger.info(f"Running pg_receivewal to stream WAL to {pg_wal_path}")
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
        logger.info(f"pg_receivewal output: {result.stdout}")
        if result.returncode != 0:
            print(f"pg_receivewal failed: {result.stderr}", file=sys.stderr)
            sys.exit(1)

        partial_wal = pg_wal_path / f"{end_walfile}.partial"
        if partial_wal.exists():
            final_wal = pg_wal_path / end_walfile
            logger.info(f"FILE: rename {partial_wal} -> {final_wal}")
            partial_wal.rename(final_wal)

        postmaster_pid = Path(clone_dir) / "postmaster.pid"
        if postmaster_pid.exists():
            logger.info(f"FILE: delete {postmaster_pid}")
            postmaster_pid.unlink()

    finally:
        with conn.cursor() as cur:
            logger.info("DB: SELECT pg_drop_replication_slot('pg_clone')")
            cur.execute("SELECT pg_drop_replication_slot('pg_clone')")
        conn.close()


if __name__ == "__main__":
    main()