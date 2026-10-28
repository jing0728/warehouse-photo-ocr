from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

# server.py binds its Store to WAREHOUSE_OCR_DATA at import time, so the
# environment has to point at a scratch directory before the import runs.
_TMP = tempfile.mkdtemp(prefix="warehouse-auto-sync-")
os.environ["WAREHOUSE_OCR_DATA"] = _TMP
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import server


CANDIDATES = {
    "86123ABC": {"quantity": 12, "fulfillment_count": 1, "upc": "123456789012"},
    "86999XYZ": {"quantity": 3, "fulfillment_count": 1, "upc": ""},
}


class AutoNetSuiteSyncTests(unittest.TestCase):
    def setUp(self):
        self._original_fetch = server.fetch_so_candidates
        with server._AUTO_SYNC_LOCK:
            server._AUTO_SYNC_RUNNING.clear()
            server._AUTO_SYNC_ERRORS.clear()

    def tearDown(self):
        server.fetch_so_candidates = self._original_fetch

    def test_run_so_sync_stores_candidates_for_every_package(self):
        job = server.STORE.create_job("SO770001")
        sibling = server.STORE.create_job("SO770001")
        server.fetch_so_candidates = lambda so: (CANDIDATES, {"so_number": "SO770001"})
        with server._AUTO_SYNC_LOCK:
            server._AUTO_SYNC_RUNNING.add("770001")
        server.run_so_sync("SO770001", None, None)
        for job_id in (job["id"], sibling["id"]):
            refreshed = server.STORE.get_job(job_id)
            self.assertEqual({c["sku"] for c in refreshed["netsuite_candidates"]}, set(CANDIDATES))
            self.assertTrue(refreshed["netsuite_synced_at"])
        state = server.auto_sync_state("SO770001")
        self.assertFalse(state["running"])
        self.assertIsNone(state["error"])

    def test_run_so_sync_failure_is_reported_not_raised(self):
        server.STORE.create_job("SO770002")

        def boom(so):
            raise RuntimeError("netsuite unreachable")

        server.fetch_so_candidates = boom
        with server._AUTO_SYNC_LOCK:
            server._AUTO_SYNC_RUNNING.add("770002")
        server.run_so_sync("SO770002", None, None)
        state = server.auto_sync_state("SO770002")
        self.assertFalse(state["running"])
        self.assertIn("netsuite unreachable", state["error"])

    def test_start_dedupes_while_a_sync_is_running(self):
        with server._AUTO_SYNC_LOCK:
            server._AUTO_SYNC_RUNNING.add("770003")
        self.assertFalse(server.start_so_auto_sync("SO770003", None, None))
        # The SO prefix must not defeat the dedup key.
        self.assertFalse(server.start_so_auto_sync("770003", None, None))

    def test_attach_auto_sync_marks_running_jobs(self):
        job = server.STORE.create_job("SO770004")
        with server._AUTO_SYNC_LOCK:
            server._AUTO_SYNC_RUNNING.add("770004")
        annotated = server.attach_auto_sync(server.STORE.get_job(job["id"]))
        self.assertTrue(annotated["netsuite_auto_sync"]["running"])


if __name__ == "__main__":
    unittest.main()
