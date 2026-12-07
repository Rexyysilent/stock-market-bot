"""Synthetic acceptance tests for immutable, non-classifying feature evidence."""
import copy
import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ledger.db import connect
from ledger.feature_evidence import read_feature_evidence
from ledger.ingest import ingest_file


def document():
    return {
        "schema_version": "2.9", "pipeline_version": "2.6.6",
        "generated_at": "2026-11-30T22:00:00Z",
        "fixture_metadata": {"data_kind": "synthetic-fixture"},
        "health": {"status": "OK", "errors": []},
        "universe": {"instrumented_tickers": ["SYNTH-A", "SYNTH-B"]},
        "run_context": {"latest_completed_session": "2026-11-30"},
        "sections": {"technicals": [{
            "ticker": "SYNTH-A", "record_id": "synthetic-technical-a",
            "as_of": "2026-11-30T21:00:00Z", "observed_at": "2026-11-30T21:59:00Z",
            "source_session": "2026-11-30", "session_complete": True,
            "rsi_divergence": "BULLISH", "rsi": 30.0,
            "daily_change_pct": 0, "volume_ratio": None,
            "alerts": ["Synthetic divergence observation"], "source": "synthetic",
        }]},
    }


class FeatureEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "ledger.db"
        self.conn = connect(self.db)
        self.addCleanup(self.conn.close)
        self.archive = self.root / "2026-11-30_220000Z.json"

    def ingest(self, data=None):
        self.archive.write_text(json.dumps(data if data is not None else document()),
                                encoding="utf-8")
        ingest_file(self.archive, self.conn)
        return read_feature_evidence(self.db, self.archive.stem)

    @staticmethod
    def row(audit, ticker="SYNTH-A"):
        return next(row for row in audit["rows"] if row["ticker"] == ticker)

    def test_standalone_observation_does_not_become_signal_or_outcome(self):
        audit = self.ingest()
        row = self.row(audit)
        self.assertEqual(row["technical_record_status"], "recorded")
        self.assertEqual(row["emitted_classifications"], [])
        self.assertEqual(row["observations"][0]["diagnostic_eligibility"], "eligible")
        self.assertEqual(audit["archive_quality"]["synthetic_status"], "declared_synthetic")
        for table in ("signals", "signal_sightings", "outcomes"):
            self.assertEqual(self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)

    def test_zero_null_absent_and_missing_member_stay_distinct(self):
        audit = self.ingest()
        features = {f["feature"]: f for f in self.row(audit)["observations"][0]["features"]}
        self.assertEqual(features["daily_change_pct"], {
            "feature": "daily_change_pct", "status": "recorded", "value": 0})
        self.assertEqual(features["volume_ratio"]["status"], "unavailable")
        self.assertEqual(features["sma_200"]["status"], "not_recorded")
        self.assertEqual(self.row(audit, "SYNTH-B")["technical_record_status"], "not_recorded")
        self.assertEqual(self.row(audit, "SYNTH-B")["observations"], [])

    def test_replay_is_identical_and_bound_to_exact_bytes(self):
        first = self.ingest()
        before = tuple(self.conn.execute("SELECT * FROM feature_evidence_runs").fetchone())
        ingest_file(self.archive, self.conn)
        self.assertEqual(before, tuple(self.conn.execute("SELECT * FROM feature_evidence_runs").fetchone()))
        self.assertEqual(first["brief_sha256"], hashlib.sha256(self.archive.read_bytes()).hexdigest())
        record = self.row(first)["observations"][0]
        self.assertEqual(record["archive_pointer"], "/sections/technicals/0")
        self.assertEqual(record["source_record_id"], "synthetic-technical-a")
        self.assertEqual(record["observed_at"], "2026-11-30T21:59:00Z")

    def test_source_error_is_retained_without_zero_imputation(self):
        data = document()
        data["sections"]["technicals"] = [{"ticker": "SYNTH-A", "error": "synthetic unavailable"}]
        record = self.row(self.ingest(data))["observations"][0]
        self.assertEqual(record["source_error"], "synthetic unavailable")
        self.assertEqual(record["diagnostic_eligibility"], "ineligible")
        self.assertIn("source_record_reports_error", record["eligibility_reasons"])
        self.assertTrue(all(f["status"] == "not_recorded" for f in record["features"]))

    def test_stale_session_and_explicit_withheld_ids(self):
        data = document()
        data["sections"]["technicals"][0].update(source_session="2026-11-27", signal_eligible=False)
        row = self.row(self.ingest(data))
        self.assertIn("stale_source_session", row["observations"][0]["eligibility_reasons"])
        self.assertEqual(row["explicitly_withheld_technical_source_ids"], ["synthetic-technical-a"])
        self.assertEqual(row["classification_source_ids"], [])

    def test_missing_and_naive_observation_time_are_never_run_time(self):
        for value, reason in ((None, "observation_time_missing"),
                              ("2026-11-30T21:59:00", "observation_time_timezone_missing")):
            with self.subTest(value=value):
                data = document()
                data["sections"]["technicals"][0]["observed_at"] = value
                archive = self.root / f"separate-{reason}.json"
                archive.write_text(json.dumps(data), encoding="utf-8")
                ingest_file(archive, self.conn)
                record = self.row(read_feature_evidence(self.db, archive.stem))["observations"][0]
                self.assertIsNone(record["observed_at"])
                self.assertEqual(record["diagnostic_eligibility"], "unknown")
                self.assertIn(reason, record["eligibility_reasons"])

    def test_future_and_incomplete_observations_fail_checks(self):
        data = document()
        data["sections"]["technicals"][0].update(
            as_of="2026-12-01T21:00:00Z", observed_at="2026-12-01T22:00:00Z",
            session_complete=False, source_session="2026-12-01")
        record = self.row(self.ingest(data))["observations"][0]
        self.assertEqual(record["diagnostic_eligibility"], "ineligible")
        for reason in ("source_time_after_archive_completion", "observation_after_archive_completion",
                       "source_session_incomplete", "source_session_after_latest_completed"):
            self.assertIn(reason, record["eligibility_reasons"])

    def test_conflicting_rows_remain_separate_without_voting(self):
        data = document()
        second = copy.deepcopy(data["sections"]["technicals"][0])
        second.update(rsi_divergence="BEARISH", record_id="synthetic-technical-b")
        data["sections"]["technicals"].append(second)
        row = self.row(self.ingest(data))
        self.assertEqual(len(row["observations"]), 2)
        self.assertEqual(row["multiple_record_values"], ["rsi_divergence"])
        self.assertNotEqual(row["observations"][0]["evidence_id"], row["observations"][1]["evidence_id"])
        self.assertEqual(row["emitted_classifications"], [])

    def test_other_classification_is_context_not_invented_source_membership(self):
        data = document()
        data["sections"]["confluence"] = [{
            "ticker": "SYNTH-A", "record_id": "synthetic-confluence",
            "as_of": "2026-11-30T21:00:00Z",
            "families": ["options", "social"], "confluence_score": 2,
        }]
        row = self.row(self.ingest(data))
        self.assertEqual(row["classification_source_ids"], ["synthetic-confluence"])
        self.assertFalse(row["classification_lineage_assessed"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0], 3)

    def test_outside_cohort_record_is_visible_but_not_promoted(self):
        data = document()
        data["sections"]["technicals"][0]["ticker"] = "SYNTH-OUT"
        row = self.row(self.ingest(data), "SYNTH-OUT")
        self.assertFalse(row["in_archived_cohort"])
        self.assertIn("outside_archived_instrumented_cohort",
                      row["observations"][0]["eligibility_reasons"])

    def test_malformed_section_is_unknown_and_unassigned_rows_keep_pointers(self):
        data = document()
        data["sections"]["technicals"] = {"wrong": "shape"}
        audit = self.ingest(data)
        self.assertEqual(audit["technical_section_status"], "invalid")
        self.assertEqual(self.row(audit)["technical_record_status"], "unknown_section_format")
        data["sections"]["technicals"] = [None, {"ticker": "lowercase"}]
        other = self.root / "malformed-rows.json"
        other.write_text(json.dumps(data), encoding="utf-8")
        ingest_file(other, self.conn)
        audit = read_feature_evidence(self.db, other.stem)
        self.assertEqual([r["archive_pointer"] for r in audit["unassigned_records"]],
                         ["/sections/technicals/0", "/sections/technicals/1"])

    def test_nonfinite_and_boolean_measurements_do_not_become_zero(self):
        data = document()
        data["sections"]["technicals"][0].update(rsi=float("nan"), volume_ratio=True)
        record = self.row(self.ingest(data))["observations"][0]
        values = {f["feature"]: f for f in record["features"]}
        self.assertEqual(values["rsi"]["status"], "invalid")
        self.assertEqual(values["volume_ratio"]["status"], "invalid")
        self.assertEqual(record["diagnostic_eligibility"], "ineligible")

    def test_append_only_guards_and_digest_detection(self):
        self.ingest()
        for sql in ("DELETE FROM feature_evidence_runs",
                    "UPDATE feature_evidence_runs SET payload_json='{}'"):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                self.conn.execute(sql)
            self.conn.rollback()
        self.conn.execute("DROP TRIGGER feature_evidence_no_update")
        self.conn.execute("UPDATE feature_evidence_runs SET payload_json='{}'")
        self.conn.commit()
        with self.assertRaisesRegex(ValueError, "binding mismatch"):
            read_feature_evidence(self.db, self.archive.stem)

    def test_failed_audit_write_rolls_back_the_entire_new_run(self):
        self.archive.write_text(json.dumps(document()), encoding="utf-8")
        with patch("ledger.ingest.store_feature_evidence", side_effect=ValueError("synthetic failure")):
            with self.assertRaisesRegex(ValueError, "synthetic failure"):
                ingest_file(self.archive, self.conn)
        for table in ("runs", "run_cohorts", "run_evidence", "signals", "feature_evidence_runs"):
            self.assertEqual(self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)

    def test_old_database_is_not_backfilled_on_read(self):
        self.ingest()
        self.conn.execute("DROP TABLE feature_evidence_runs")
        self.conn.commit()
        audit = read_feature_evidence(self.db, self.archive.stem)
        self.assertEqual(audit["status"], "not_recorded")
        self.assertIsNone(self.conn.execute("SELECT name FROM sqlite_master "
                                            "WHERE name='feature_evidence_runs'").fetchone())

    def test_missing_database_is_not_created(self):
        target = self.root / "missing.db"
        with self.assertRaises(sqlite3.OperationalError):
            read_feature_evidence(target, "missing")
        self.assertFalse(target.exists())

    def test_enormous_json_integer_is_invalid_without_losing_other_evidence(self):
        data = document()
        data["sections"]["technicals"][0]["rsi"] = 10 ** 1000
        data["sections"]["confluence"] = [{
            "ticker": "SYNTH-A", "record_id": "retained-classification",
            "families": ["social", "options"], "confluence_score": 2,
        }]
        row = self.row(self.ingest(data))
        feature = next(f for f in row["observations"][0]["features"] if f["feature"] == "rsi")
        self.assertEqual(feature["status"], "invalid")
        self.assertEqual(row["classification_source_ids"], ["retained-classification"])

    def test_insert_replace_cannot_bypass_append_only_trigger(self):
        self.ingest()
        stored = tuple(self.conn.execute("SELECT * FROM feature_evidence_runs").fetchone())
        with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
            self.conn.execute("INSERT OR REPLACE INTO feature_evidence_runs "
                              "VALUES(?,?,?,?,?)", (stored[0], stored[1], stored[2], "{}", "changed"))
        self.conn.rollback()
        self.assertEqual(stored, tuple(self.conn.execute("SELECT * FROM feature_evidence_runs").fetchone()))

    def test_inconsistent_source_timestamp_and_session_are_flagged(self):
        data = document()
        data["sections"]["technicals"][0]["as_of"] = "2000-01-01T21:00:00Z"
        record = self.row(self.ingest(data))["observations"][0]
        self.assertEqual(record["diagnostic_eligibility"], "ineligible")
        self.assertIn("source_timestamp_session_mismatch", record["eligibility_reasons"])

    def test_impossible_numeric_domains_are_invalid(self):
        data = document()
        data["sections"]["technicals"][0].update(
            rsi=150, volume_ratio=-2, volume_ratio_baseline_n=0.5,
            pct_from_52w_high=4, pct_from_52w_low=-1, sma_50=0)
        record = self.row(self.ingest(data))["observations"][0]
        features = {f["feature"]: f for f in record["features"]}
        for name in ("rsi", "volume_ratio", "volume_ratio_baseline_n",
                     "pct_from_52w_high", "pct_from_52w_low", "sma_50"):
            self.assertEqual(features[name]["status"], "invalid")

    def test_cli_filters_saved_rows_and_reports_unknown_run(self):
        self.ingest()
        command = [sys.executable, "-m", "ledger", "features", "--db", str(self.db),
                   "--run-id", self.archive.stem, "--ticker", "SYNTH-A"]
        result = subprocess.run(command, capture_output=True, text=True, check=True)
        self.assertEqual([row["ticker"] for row in json.loads(result.stdout)["rows"]], ["SYNTH-A"])
        command[command.index("--run-id") + 1] = "absent"
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("unknown archive run", result.stderr)

    def _seal_older_version(self, version=1):
        import ledger.ingest as ingest_module
        real = ingest_module.build_feature_evidence

        def older(*args, **kwargs):
            audit = real(*args, **kwargs)
            if version is None:
                del audit["derivation_version"]
            else:
                audit["derivation_version"] = version
            return audit
        with patch("ledger.ingest.build_feature_evidence", side_effect=older):
            self.ingest()
        return real

    @staticmethod
    def _changed(real):
        def changed(*args, **kwargs):
            audit = real(*args, **kwargs)
            for obs in audit["rows"][0]["observations"]:
                obs["eligibility_reasons"] = ["some_new_reason"]
            return audit
        return changed

    def test_replay_keeps_sealed_evidence_when_older_derivation_differs(self):
        real = self._seal_older_version(1)
        before = tuple(self.conn.execute("SELECT * FROM feature_evidence_runs").fetchone())
        with patch("ledger.ingest.build_feature_evidence", side_effect=self._changed(real)):
            ingest_file(self.archive, self.conn)
        self.assertEqual(before, tuple(self.conn.execute("SELECT * FROM feature_evidence_runs").fetchone()))

    def test_replay_of_row_lacking_derivation_version_keeps_it_and_reads(self):
        real = self._seal_older_version(None)
        before = tuple(self.conn.execute("SELECT * FROM feature_evidence_runs").fetchone())
        self.assertNotIn("derivation_version", json.loads(before[3]))
        with patch("ledger.ingest.build_feature_evidence", side_effect=self._changed(real)):
            ingest_file(self.archive, self.conn)
        self.assertEqual(before, tuple(self.conn.execute("SELECT * FROM feature_evidence_runs").fetchone()))
        self.assertEqual(read_feature_evidence(self.db, self.archive.stem)["status"], "recorded")

    def test_read_marks_whether_derivation_is_current(self):
        self.ingest()
        self.assertIs(read_feature_evidence(self.db, self.archive.stem)["derivation_current"], True)

    def test_read_marks_older_derivation_as_not_current(self):
        self._seal_older_version(2)
        saved = read_feature_evidence(self.db, self.archive.stem, ticker="SYNTH-A")
        self.assertIs(saved["derivation_current"], False)

    def test_same_version_replay_difference_is_a_mutation(self):
        import ledger.ingest as ingest_module
        self.ingest()
        real = ingest_module.build_feature_evidence
        with patch("ledger.ingest.build_feature_evidence", side_effect=self._changed(real)):
            with self.assertRaisesRegex(ValueError, "mutation detected"):
                ingest_file(self.archive, self.conn)

    def test_replay_rejects_stored_row_whose_seal_does_not_match(self):
        real = self._seal_older_version(1)
        self.conn.execute("DROP TRIGGER feature_evidence_no_update")
        self.conn.execute("UPDATE feature_evidence_runs SET payload_sha256=?", ("0" * 64,))
        self.conn.commit()
        with patch("ledger.ingest.build_feature_evidence", side_effect=real):
            with self.assertRaisesRegex(ValueError, "mutation detected"):
                ingest_file(self.archive, self.conn)

    def test_replay_with_binding_mismatch_is_still_rejected(self):
        import ledger.ingest as ingest_module
        self.ingest()
        real = ingest_module.build_feature_evidence
        for key, value in (("cohort_sha256", "0" * 64), ("archive_quality", {"x": 1}),
                           ("brief_sha256", "1" * 64), ("pipeline_version", "9.9.9")):
            def changed(*args, key=key, value=value, **kwargs):
                audit = real(*args, **kwargs)
                audit[key] = value
                return audit
            with patch("ledger.ingest.build_feature_evidence", side_effect=changed):
                with self.assertRaisesRegex(ValueError, "mutation detected"):
                    ingest_file(self.archive, self.conn)
            self.conn.rollback()

    def test_session_is_compared_in_source_utc_offset(self):
        data = document()
        data["run_context"]["latest_completed_session"] = "2026-11-30"
        data["sections"]["technicals"][0]["as_of"] = "2026-11-30T00:00:00+09:00"
        data["sections"]["technicals"][0]["observed_at"] = "2026-11-30T21:59:00Z"
        record = self.row(self.ingest(data))["observations"][0]
        self.assertNotIn("source_timestamp_session_mismatch", record["eligibility_reasons"])

    def test_cli_output_is_safe_on_cp1252_redirected_stdout(self):
        data = document()
        data["sections"]["technicals"][0]["alerts"] = ["🔥 hot ⚠️"]
        self.ingest(data)
        env = {**__import__("os").environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}
        command = [sys.executable, "-m", "ledger", "features", "--db", str(self.db),
                   "--run-id", self.archive.stem]
        result = subprocess.run(command, capture_output=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr.decode("ascii", "replace"))
        alerts = json.loads(result.stdout.decode("ascii"))["rows"][0]["observations"][0]["alerts"]
        self.assertEqual(alerts, ["🔥 hot ⚠️"])

    def test_immature_baseline_marker_is_kept_and_blocks_eligibility(self):
        data = document()
        data["sections"]["technicals"][0].update(
            volume_ratio_z=3.0, volume_ratio_baseline_n=17,
            volume_ratio_baseline_immature=True)
        record = self.row(self.ingest(data))["observations"][0]
        features = {f["feature"]: f for f in record["features"]}
        self.assertEqual(features["volume_ratio_baseline_immature"],
                         {"feature": "volume_ratio_baseline_immature",
                          "status": "recorded", "value": True})
        self.assertEqual(record["eligibility_reasons"], ["volume_ratio_baseline_immature"])
        self.assertEqual(record["diagnostic_eligibility"], "ineligible")

    def test_immature_marker_without_recorded_z_does_not_block(self):
        data = document()
        data["sections"]["technicals"][0].update(
            rsi=55.0, volume_ratio_z=None, volume_ratio_baseline_n=3,
            volume_ratio_baseline_immature=True)
        record = self.row(self.ingest(data))["observations"][0]
        self.assertEqual(record["eligibility_reasons"], [])
        self.assertEqual(record["diagnostic_eligibility"], "eligible")

    def test_mature_baseline_with_recorded_z_is_eligible(self):
        data = document()
        data["sections"]["technicals"][0].update(
            volume_ratio_z=3.0, volume_ratio_baseline_n=30,
            volume_ratio_baseline_immature=False)
        record = self.row(self.ingest(data))["observations"][0]
        self.assertEqual(record["diagnostic_eligibility"], "eligible")

    def test_only_boolean_markers_is_not_a_recorded_measurement(self):
        data = document()
        row = data["sections"]["technicals"][0]
        for name in ("rsi", "daily_change_pct", "rsi_divergence"):
            row.pop(name)
        row["vulture"] = False
        record = self.row(self.ingest(data))["observations"][0]
        self.assertEqual(record["diagnostic_eligibility"], "unknown")
        self.assertIn("no_recorded_measurement", record["eligibility_reasons"])

    def test_only_baseline_count_is_not_a_recorded_measurement(self):
        data = document()
        row = data["sections"]["technicals"][0]
        for name in ("rsi", "daily_change_pct", "rsi_divergence"):
            row.pop(name)
        row["volume_ratio_baseline_n"] = 30
        record = self.row(self.ingest(data))["observations"][0]
        self.assertEqual(record["diagnostic_eligibility"], "unknown")
        self.assertIn("no_recorded_measurement", record["eligibility_reasons"])

    def test_nonutc_offset_date_differing_from_session_is_flagged(self):
        data = document()
        data["sections"]["technicals"][0]["as_of"] = "2026-11-29T23:00:00+09:00"
        data["sections"]["technicals"][0]["observed_at"] = "2026-11-30T21:59:00Z"
        record = self.row(self.ingest(data))["observations"][0]
        self.assertIn("source_timestamp_session_mismatch", record["eligibility_reasons"])

    def test_equal_numeric_values_are_not_a_conflict(self):
        data = document()
        second = copy.deepcopy(data["sections"]["technicals"][0])
        second.update(rsi=30, record_id="synthetic-technical-b")
        data["sections"]["technicals"].append(second)
        row = self.row(self.ingest(data))
        self.assertEqual(row["multiple_record_values"], [])

    def test_ticker_filter_is_uppercased_and_unknown_ticker_reported(self):
        self.ingest()
        lower = read_feature_evidence(self.db, self.archive.stem, ticker="synth-a")
        self.assertEqual([r["ticker"] for r in lower["rows"]], ["SYNTH-A"])
        unknown = read_feature_evidence(self.db, self.archive.stem, ticker="nope")
        self.assertEqual(unknown["status"], "ticker_not_in_audit")
        self.assertEqual(unknown["rows"], [])


if __name__ == "__main__":
    unittest.main()
