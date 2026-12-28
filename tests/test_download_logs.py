import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock
from urllib import error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import download_logs as dl  # noqa: E402

BASE = dl.parse_time("2026-12-25 09:00:00")


def make_logs(n, span_ms, identical=False):
    """span_ms の範囲に n 件のログを作る。identical=True なら全件同じ内容にする。"""
    logs = []
    for i in range(n):
        ts = BASE + (i * span_ms) // n
        msg = "same message" if identical else f"log {i}"
        logs.append({"timestamp": ts, "level": "INFO", "message": msg})
    return logs


def fake_api(logs, calls):
    """本物の NRQL と同じ動き: SINCE 含む / UNTIL 含まない、新しい順に最大 5,000 件。"""
    def fetch(a, b):
        calls.append((a, b))
        hit = [dict(r) for r in logs if a <= r["timestamp"] < b]
        hit.sort(key=lambda r: r["timestamp"], reverse=True)
        return hit[: dl.LIMIT]
    return fetch


def fake_count(logs, calls, n_buckets=100):
    """TIMESERIES の模擬。区間の開始は秒単位に丸める。"""
    def count(a, b):
        calls.append((a, b))
        edges = [a + (b - a) * i // n_buckets for i in range(n_buckets + 1)]
        return [(s // 1000 * 1000, e // 1000 * 1000, sum(s <= r["timestamp"] < e for r in logs))
                for s, e in zip(edges, edges[1:])]
    return count


class DownloadTest(unittest.TestCase):
    def test_timeseries_reduces_calls(self):
        span = 3600_000
        logs = make_logs(50_000, span)
        calls, counts = [], []
        rows = dl.download_logs(fake_api(logs, calls), BASE, BASE + span, log=lambda *_: None,
                                count=fake_count(logs, counts))
        self.assertEqual(len(rows), 50_000)
        self.assertEqual(len(counts), 1)
        self.assertLessEqual(len(calls), 13)

    def test_timeseries_covers_whole_range(self):
        span = 3600_000
        logs = make_logs(20_000, 600_000)  # 先頭 10 分に集中
        logs += [{"timestamp": BASE + span - 1, "message": "last"}]
        start = BASE + 0
        counts = []
        windows = dl.plan_windows(fake_count(logs, counts, n_buckets=6), start, BASE + span)
        self.assertEqual(windows[0][0], start)
        self.assertEqual(windows[-1][1], BASE + span)
        for (_, e), (s, _) in zip(windows, windows[1:]):
            self.assertEqual(e, s)
        self.assertGreater(len(counts), 1)
        rows = dl.download_logs(fake_api(logs, []), start, BASE + span, log=lambda *_: None,
                                count=fake_count(logs, [], n_buckets=6))
        self.assertEqual(len(rows), len(logs))

    def test_empty_count_falls_back(self):
        logs = make_logs(6000, 60_000)
        rows = dl.download_logs(fake_api(logs, []), BASE, BASE + 60_000, log=lambda *_: None,
                                count=lambda a, b: [])
        self.assertEqual(len(rows), 6000)

    def test_paging_over_5000_rows(self):
        logs = make_logs(12345, 3600_000)
        calls = []
        rows = dl.download_logs(fake_api(logs, calls), BASE, BASE + 3600_000, log=lambda *_: None)
        self.assertEqual(len(rows), 12345)
        self.assertEqual(sorted(r["message"] for r in rows), sorted(r["message"] for r in logs))
        self.assertGreater(len(calls), 1)

    def test_each_api_call_is_logged(self):
        logs = make_logs(6000, 60_000)
        calls, messages = [], []
        dl.download_logs(fake_api(logs, calls), BASE, BASE + 60_000, log=messages.append)
        self.assertEqual(sum("を取得中" in m for m in messages), len(calls))
        self.assertTrue(any("時間帯を分割します" in m for m in messages))

    def test_identical_logs_are_kept(self):
        logs = make_logs(6000, 1000, identical=True)
        rows = dl.download_logs(fake_api(logs, []), BASE, BASE + 1000, log=lambda *_: None)
        self.assertEqual(len(rows), 6000)

    def test_exactly_5000_in_window(self):
        logs = make_logs(5000, 60_000)
        rows = dl.download_logs(fake_api(logs, []), BASE, BASE + 60_000, log=lambda *_: None)
        self.assertEqual(len(rows), 5000)

    def test_single_millisecond_overflow_raises(self):
        logs = [{"timestamp": BASE, "message": "x"} for _ in range(5000)]
        with self.assertRaises(dl.DownloadError):
            dl.download_logs(fake_api(logs, []), BASE, BASE + 10, log=lambda *_: None)

    def test_parse_time_defaults_to_jst(self):
        self.assertEqual(dl.parse_time("2026-12-25 09:00:00"), dl.parse_time("2026-12-25T00:00:00Z"))
        self.assertEqual(dl.parse_time("2026-12-25T09:00:00+09:00"), dl.parse_time("2026-12-25 09:00:00"))

    def test_csv_output(self):
        rows = [
            {"timestamp": BASE + 5, "message": "b", "extra": "x"},
            {"timestamp": BASE, "message": "a, \"quoted\""},
        ]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "out.csv")
            dl.write_csv(rows, path)
            with open(path, "rb") as f:
                self.assertTrue(f.read(3) == b"\xef\xbb\xbf")
            with open(path, encoding="utf-8-sig", newline="") as f:
                table = list(csv_reader(f))
        self.assertEqual(table[0], ["timestamp_jst", "timestamp", "level", "message", "extra"])
        self.assertEqual(table[1][3], 'a, "quoted"')
        self.assertEqual(table[1][0], "2026-12-25 09:00:00.000")
        self.assertEqual(table[2][4], "x")
        self.assertEqual(table[1][2], "")


    def test_csv_selected_columns(self):
        rows = [{"timestamp": BASE, "level": "INFO", "message": "a", "extra": "x"}]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "out.csv")
            dl.write_csv(rows, path, ["message", "timestamp_jst", "missing"])
            with open(path, encoding="utf-8-sig", newline="") as f:
                table = list(csv_reader(f))
        self.assertEqual(table, [["message", "timestamp_jst", "missing"],
                                 ["a", "2026-12-25 09:00:00.000", ""]])

    def test_jsonl_selected_columns(self):
        rows = [{"timestamp": BASE, "level": "INFO", "message": "a"}]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "out.jsonl")
            dl.write_jsonl(rows, path, ["message", "missing"])
            with open(path, encoding="utf-8") as f:
                self.assertEqual(json.loads(f.read()), {"message": "a", "missing": None})


def csv_reader(f):
    import csv
    return csv.reader(f)


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class FetchTest(unittest.TestCase):
    def test_retry_on_503_then_success(self):
        ok = _Resp(json.dumps({"data": {"actor": {"account": {"nrql": {"results": [{"timestamp": 1}]}}}}}).encode())
        err = error.HTTPError("u", 503, "busy", {}, io.BytesIO(b""))
        sleeps = []
        with mock.patch.object(dl.request, "urlopen", side_effect=[err, ok]):
            fetch = dl.make_fetcher("k", 1, dl.ENDPOINTS["jp"], sleep=sleeps.append)
            self.assertEqual(fetch(0, 10), [{"timestamp": 1}])
        self.assertEqual(sleeps, [1])

    def test_graphql_error_raises(self):
        resp = _Resp(json.dumps({"errors": [{"message": "NRQL Syntax Error"}]}).encode())
        with mock.patch.object(dl.request, "urlopen", return_value=resp):
            fetch = dl.make_fetcher("k", 1, dl.ENDPOINTS["us"])
            with self.assertRaises(dl.DownloadError):
                fetch(0, 10)

    def test_nrql_contains_where_and_range(self):
        resp = _Resp(json.dumps({"data": {"actor": {"account": {"nrql": {"results": []}}}}}).encode())
        with mock.patch.object(dl.request, "urlopen", return_value=resp) as m:
            dl.make_fetcher("k", 1, dl.ENDPOINTS["us"], "level = 'ERROR'")(100, 200)
        sent = json.loads(m.call_args[0][0].data)
        self.assertEqual(sent["variables"]["nrql"], "SELECT * FROM Log WHERE level = 'ERROR' SINCE 100 UNTIL 200 LIMIT 5000")

    def test_count_uses_timeseries(self):
        result = [{"beginTimeSeconds": 100, "endTimeSeconds": 160, "count": 42}]
        resp = _Resp(json.dumps({"data": {"actor": {"account": {"nrql": {"results": result}}}}}).encode())
        with mock.patch.object(dl.request, "urlopen", return_value=resp) as m:
            buckets = dl.make_fetcher("k", 1, dl.ENDPOINTS["us"], "level = 'ERROR'").count(100_000, 160_000)
        sent = json.loads(m.call_args[0][0].data)
        self.assertEqual(sent["variables"]["nrql"],
                         "SELECT count(*) AS 'count' FROM Log WHERE level = 'ERROR' SINCE 100000 UNTIL 160000 TIMESERIES MAX")
        self.assertEqual(buckets, [(100_000, 160_000, 42)])

    def test_nrql_is_logged_without_api_key(self):
        resp = _Resp(json.dumps({"data": {"actor": {"account": {"nrql": {"results": []}}}}}).encode())
        messages = []
        with mock.patch.object(dl.request, "urlopen", return_value=resp):
            dl.make_fetcher("secret-key", 1, dl.ENDPOINTS["us"], log=messages.append)(100, 200)
        self.assertEqual(len(messages), 1)
        self.assertIn("SINCE 100 UNTIL 200", messages[0])
        self.assertNotIn("secret-key", messages[0])


class ConfigTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)

    def write_config(self, name, where="level = 'INFO'", **extra):
        with open(name, "w", encoding="utf-8") as f:
            json.dump({"where": where, "start": "2026-12-25 09:00:00",
                       "end": "2026-12-25 10:00:00", **extra}, f)

    def test_columns_from_config_and_cli(self):
        self.write_config("config.json", columns=["level", "message"])
        self.assertEqual(dl.parse_args([]).columns, ["level", "message"])
        self.assertEqual(dl.parse_args(["--columns", "timestamp_jst, message"]).columns,
                         ["timestamp_jst", "message"])

    def test_columns_default_to_all(self):
        self.write_config("config.json")
        self.assertIsNone(dl.parse_args([]).columns)

    def test_invalid_columns_raise(self):
        for bad in ("message", [], [1], [""]):
            self.write_config("config.json", columns=bad)
            with self.assertRaises(dl.DownloadError):
                dl.parse_args([])

    def test_default_config_is_loaded(self):
        self.write_config("config.json", "a = 1")
        self.assertEqual(dl.parse_args([]).where, "a = 1")

    def test_cli_overrides_default_config(self):
        self.write_config("config.json", "a = 1")
        args = dl.parse_args(["--where", "b = 2"])
        self.assertEqual(args.where, "b = 2")
        self.assertEqual(args.start, "2026-12-25 09:00:00")

    def test_explicit_config_replaces_default(self):
        self.write_config("config.json", "a = 1")
        self.write_config("other.json", "c = 3")
        self.assertEqual(dl.parse_args(["--config", "other.json"]).where, "c = 3")

    def test_missing_default_config_is_optional(self):
        args = dl.parse_args(["--start", "2026-12-25 09:00:00", "--end", "2026-12-25 10:00:00"])
        self.assertEqual(args.start, "2026-12-25 09:00:00")

    def test_account_id_in_config_is_rejected(self):
        self.write_config("config.json", account_id=111)
        with self.assertRaisesRegex(dl.DownloadError, "NEW_RELIC_ACCOUNT_ID"):
            dl.parse_args([])


class AccountIdTest(unittest.TestCase):
    def test_account_id_from_env(self):
        with mock.patch.dict(os.environ, {"NEW_RELIC_ACCOUNT_ID": " 1234567 "}):
            self.assertEqual(dl.load_account_id(), 1234567)

    def test_missing_or_invalid_account_id_raises(self):
        for bad in ("", "abc", "-1"):
            with mock.patch.dict(os.environ, {"NEW_RELIC_ACCOUNT_ID": bad}):
                with self.assertRaises(dl.DownloadError):
                    dl.load_account_id()


if __name__ == "__main__":
    unittest.main()
