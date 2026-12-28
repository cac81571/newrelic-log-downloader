#!/usr/bin/env python3
"""New Relic のログを NerdGraph API で 5,000 件を超えて取得し、CSV に保存する。

標準ライブラリのみ使用（Python 3.9 以上）。
API キーは環境変数 NEW_RELIC_API_KEY、アカウント ID は NEW_RELIC_ACCOUNT_ID から読み込む。
"""
import argparse
import csv
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib import error, request

LIMIT = 5000  # NRQL の 1 回あたりの最大件数
TARGET = 4500  # 分割時の 1 回あたりの目安件数（取得中の増加に備えて余裕を持たせる）
MIN_COUNT_SPAN = 10_000  # これより短い時間帯（ミリ秒）では TIMESERIES で件数を調べない
JST = timezone(timedelta(hours=9))
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
ENDPOINTS = {
    "us": "https://api.newrelic.com/graphql",
    "eu": "https://api.eu.newrelic.com/graphql",
    "jp": "https://api.jp.newrelic.com/graphql",
}
GQL = """
query($accountId: Int!, $nrql: Nrql!) {
  actor { account(id: $accountId) { nrql(query: $nrql) { results } } }
}
"""


class DownloadError(Exception):
    """取得を続けられないときのエラー。"""


# ---------------------------------------------------------------- 時刻
def to_epoch_ms(dt):
    d = dt - EPOCH
    return (d.days * 86400 + d.seconds) * 1000 + d.microseconds // 1000


def parse_time(text):
    """'2026-12-25 09:00:00' などを epoch ミリ秒にする。オフセットが無ければ JST とみなす。"""
    s = str(text).strip().replace(" ", "T")
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        raise DownloadError(f"日時の形式が不正です: {text}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=JST)
    return to_epoch_ms(dt)


def format_jst(ms):
    dt = datetime.fromtimestamp(ms / 1000, JST)
    return dt.strftime("%Y-%m-%d %H:%M:%S.") + f"{dt.microsecond // 1000:03d}"


# ---------------------------------------------------------------- API 呼び出し
def make_fetcher(api_key, account_id, endpoint, where="", retries=5, sleep=time.sleep, log=None):
    """NRQL を実行して results を返す関数を作る。429/5xx/通信エラーは待って再試行する。"""

    where_part = f"WHERE {where} " if where.strip() else ""

    def fetch(start_ms, end_ms):
        return query(f"SELECT * FROM Log {where_part}SINCE {start_ms} UNTIL {end_ms} LIMIT {LIMIT}")

    def count(start_ms, end_ms):
        """時間帯ごとの件数を [(開始ms, 終了ms, 件数), ...] で返す。"""
        results = query(f"SELECT count(*) AS 'count' FROM Log {where_part}SINCE {start_ms} UNTIL {end_ms} TIMESERIES MAX")
        try:
            return [(int(r["beginTimeSeconds"] * 1000), int(r["endTimeSeconds"] * 1000), int(r["count"] or 0))
                    for r in results]
        except (KeyError, TypeError, ValueError):
            return []  # 想定外の形式なら分割の計画を立てず、通常の取得に任せる

    def query(nrql):
        if log:
            log(f"    NRQL: {nrql}")
        body = json.dumps({"query": GQL, "variables": {"accountId": account_id, "nrql": nrql}}).encode()
        req = request.Request(
            endpoint, data=body, method="POST",
            headers={"API-Key": api_key, "Content-Type": "application/json"},
        )
        for attempt in range(retries + 1):
            try:
                with request.urlopen(req, timeout=60) as res:
                    data = json.loads(res.read().decode("utf-8"))
                break
            except error.HTTPError as e:
                if (e.code == 429 or e.code >= 500) and attempt < retries:
                    wait = 2 ** attempt
                    print(f"  HTTP {e.code}: {wait} 秒待って再試行します", file=sys.stderr)
                    sleep(wait)
                    continue
                detail = e.read().decode("utf-8", "replace")[:500]
                raise DownloadError(f"HTTP {e.code}: {detail}")
            except (error.URLError, TimeoutError, ConnectionError) as e:
                if attempt < retries:
                    wait = 2 ** attempt
                    print(f"  通信エラー ({e}): {wait} 秒待って再試行します", file=sys.stderr)
                    sleep(wait)
                    continue
                raise DownloadError(f"通信エラー: {e}")

        if data.get("errors"):
            raise DownloadError("GraphQL エラー: " + json.dumps(data["errors"], ensure_ascii=False))
        try:
            results = data["data"]["actor"]["account"]["nrql"]["results"]
        except (KeyError, TypeError):
            raise DownloadError("応答の形式が想定と異なります: " + json.dumps(data, ensure_ascii=False)[:500])
        return results or []

    fetch.count = count
    return fetch


# ---------------------------------------------------------------- ページング（時間帯の分割）
def normalize_buckets(buckets, start_ms, end_ms):
    """件数の区間を [start_ms, end_ms) 全体を隙間なく覆う形にそろえる。"""
    merged = {}
    for a, _, n in buckets:
        a = min(max(a, start_ms), end_ms - 1)
        merged[a] = merged.get(a, 0) + n
    starts = sorted(merged)
    if not starts:
        return []
    ends = starts[1:] + [end_ms]
    result = [(a, b, merged[a]) for a, b in zip(starts, ends)]
    result[0] = (start_ms, result[0][1], result[0][2])
    return result


def plan_windows(count, start_ms, end_ms):
    """件数の分布から、1 回あたり TARGET 件程度になる取得範囲のリストを作る。

    範囲は [start_ms, end_ms) 全体を隙間なく覆う。
    """
    buckets = normalize_buckets(count(start_ms, end_ms), start_ms, end_ms)
    if not buckets:
        return [(start_ms, end_ms)]

    windows = []
    cur_start, cur_end, cur_n = start_ms, start_ms, 0
    for a, b, n in buckets:
        if n > TARGET:
            if cur_end > cur_start:
                windows.append((cur_start, cur_end))
            if MIN_COUNT_SPAN <= b - a < end_ms - start_ms:
                windows.extend(plan_windows(count, a, b))
            else:
                parts = min(b - a, -(-n // TARGET))
                edges = [a + (b - a) * i // parts for i in range(parts + 1)]
                windows.extend(zip(edges, edges[1:]))
            cur_start, cur_end, cur_n = b, b, 0
            continue
        if cur_n + n > TARGET:
            windows.append((cur_start, cur_end))
            cur_start, cur_n = a, 0
        cur_end = b
        cur_n += n
    if cur_end > cur_start:
        windows.append((cur_start, cur_end))
    return windows


def download_logs(fetch, start_ms, end_ms, log=print, count=None):
    """[start_ms, end_ms) のログを全件取得する。

    count があれば先に時間帯ごとの件数を調べ、取得範囲を分割する。
    5,000 件返ってきた時間帯は上限で切られた可能性があるので、半分に分けて取り直す。
    SINCE は境界を含み UNTIL は含まないため、分割しても重複も抜けも起きない。
    """
    rows = []
    calls = 0
    windows = [(start_ms, end_ms)]
    if count and end_ms - start_ms >= MIN_COUNT_SPAN:
        def logged_count(a, b):
            nonlocal calls
            calls += 1
            n = calls
            log(f"  [API {n}] {format_jst(a)} ～ {format_jst(b)} の件数を確認中...")
            began = time.monotonic()
            buckets = count(a, b)
            elapsed = time.monotonic() - began
            if buckets:
                log(f"  [API {n}] {sum(c for _, _, c in buckets)} 件（{elapsed:.1f} 秒）")
            else:
                log(f"  [API {n}] 件数を取得できませんでした（{elapsed:.1f} 秒）")
            return buckets

        windows = plan_windows(logged_count, start_ms, end_ms)
        log(f"  {len(windows)} 回に分けて取得します")
    stack = windows[::-1]  # 後ろから取り出すので、古い側から処理される
    while stack:
        a, b = stack.pop()
        calls += 1
        log(f"  [API {calls}] {format_jst(a)} ～ {format_jst(b)} を取得中...")
        began = time.monotonic()
        batch = fetch(a, b)
        elapsed = time.monotonic() - began
        if len(batch) < LIMIT:
            rows.extend(batch)
            log(f"  [API {calls}] {len(batch)} 件（{elapsed:.1f} 秒、累計 {len(rows)} 件）")
            continue
        if b - a <= 1:
            raise DownloadError(
                f"{format_jst(a)} の 1 ミリ秒に {LIMIT} 件以上のログがあるため、全件取得できません。"
                " --where で条件を絞ってください。"
            )
        log(f"  [API {calls}] {len(batch)} 件（{elapsed:.1f} 秒）: 上限に達したため時間帯を分割します")
        mid = (a + b) // 2
        stack.append((mid, b))
        stack.append((a, mid))
    log(f"API 呼び出し回数: {calls}")
    return rows


# ---------------------------------------------------------------- 出力
def cell(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return value


def prepare_rows(rows, columns=None):
    rows = sorted(rows, key=lambda r: int(r["timestamp"]))
    for r in rows:
        r["timestamp_jst"] = format_jst(int(r["timestamp"]))
    if columns:
        return rows, list(columns)
    fields = ["timestamp_jst", "timestamp", "level", "message"]
    for r in rows:
        for k in r:
            if k not in fields:
                fields.append(k)
    return rows, fields


def write_csv(rows, path, columns=None):
    rows, fields = prepare_rows(rows, columns)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:  # BOM 付き UTF-8（Excel 用）
        w = csv.DictWriter(f, fieldnames=fields, restval="")
        w.writeheader()
        for r in rows:
            w.writerow({k: cell(r[k]) for k in fields if k in r})


def write_jsonl(rows, path, columns=None):
    rows, fields = prepare_rows(rows, columns)
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            if columns:
                ordered = {k: r.get(k) for k in fields}
            else:
                ordered = {"timestamp_jst": r["timestamp_jst"], **r}
            f.write(json.dumps(ordered, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- コマンドライン
DEFAULT_CONFIG = "config.json"


def load_config(path):
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    if "account_id" in cfg:
        raise DownloadError("account_id は設定ファイルから削除し、環境変数 NEW_RELIC_ACCOUNT_ID に設定してください。")
    allowed = {"start", "end", "where", "region", "output", "format", "columns"}
    unknown = set(cfg) - allowed
    if unknown:
        raise DownloadError(f"設定ファイルに不明な項目があります: {', '.join(sorted(unknown))}")
    return cfg


def parse_args(argv):
    p = argparse.ArgumentParser(
        description="New Relic のログを 5,000 件の上限を超えて取得し CSV に保存します。",
        epilog="API キーは環境変数 NEW_RELIC_API_KEY、アカウント ID は NEW_RELIC_ACCOUNT_ID に設定してください。"
               "コマンドラインの指定は設定ファイルより優先されます。",
    )
    p.add_argument("--config", help=f"設定ファイル（JSON）のパス（省略時は {DEFAULT_CONFIG} があれば読み込む）")
    p.add_argument("--start", help="開始日時（含む）。例: '2026-12-25 09:00:00'（JST）")
    p.add_argument("--end", help="終了日時（含まない）。例: '2026-12-25 10:00:00'（JST）")
    p.add_argument("--where", help="NRQL の WHERE 条件。例: \"service_name = 'my-app'\"")
    p.add_argument("--region", choices=sorted(ENDPOINTS), help="リージョン（既定: us）")
    p.add_argument("--output", help="出力ファイル（既定: newrelic_logs.csv）")
    p.add_argument("--format", choices=["csv", "jsonl"], help="出力形式（既定: csv）")
    p.add_argument("--columns", help="出力する列をカンマ区切りで指定。例: timestamp_jst,level,message（既定: すべての列）")
    args = p.parse_args(argv)

    config_path = args.config
    if config_path is None and os.path.isfile(DEFAULT_CONFIG):
        config_path = DEFAULT_CONFIG
    cfg = load_config(config_path) if config_path else {}
    for name in ("start", "end", "where", "region", "output", "format"):
        if getattr(args, name) is None:
            setattr(args, name, cfg.get(name))
    args.region = args.region or "us"
    args.output = args.output or "newrelic_logs.csv"
    args.format = args.format or "csv"
    args.where = args.where or ""
    if args.columns is not None:
        args.columns = [c.strip() for c in args.columns.split(",")]
    else:
        args.columns = cfg.get("columns")
    if args.columns is not None:
        cols = args.columns
        if not isinstance(cols, list) or not cols or not all(isinstance(c, str) and c.strip() for c in cols):
            raise DownloadError('columns は列名のリストで指定してください。例: ["timestamp_jst", "level", "message"]')
        args.columns = list(dict.fromkeys(c.strip() for c in cols))

    missing = [n for n in ("start", "end") if getattr(args, n) is None]
    if missing:
        p.error("次の指定が必要です: " + ", ".join("--" + n for n in missing))
    return args


def load_account_id():
    value = os.environ.get("NEW_RELIC_ACCOUNT_ID", "").strip()
    if not value:
        raise DownloadError("環境変数 NEW_RELIC_ACCOUNT_ID に New Relic のアカウント ID を設定してください。")
    if not (value.isascii() and value.isdigit()):
        raise DownloadError(f"環境変数 NEW_RELIC_ACCOUNT_ID は数値で指定してください: {value}")
    return int(value)


def log(message):
    print(message, flush=True)


def main(argv=None):
    try:
        args = parse_args(argv)
        api_key = os.environ.get("NEW_RELIC_API_KEY", "").strip()
        if not api_key:
            raise DownloadError("環境変数 NEW_RELIC_API_KEY に User API キー（NRAK-...）を設定してください。")
        account_id = load_account_id()
        start_ms, end_ms = parse_time(args.start), parse_time(args.end)
        if start_ms >= end_ms:
            raise DownloadError("開始日時は終了日時より前にしてください。")

        endpoint = ENDPOINTS[args.region]
        print(f"取得期間: {format_jst(start_ms)} ～ {format_jst(end_ms)} (JST) / リージョン: {args.region}")
        log(f"API: {endpoint} / アカウント ID: {account_id}")
        fetch = make_fetcher(api_key, account_id, endpoint, args.where, log=log)
        rows = download_logs(fetch, start_ms, end_ms, log=log, count=fetch.count)
        log(f"{args.output} に書き込み中...")

        if args.columns and rows:
            absent = [c for c in args.columns if c != "timestamp_jst" and not any(c in r for r in rows)]
            if absent:
                print(f"警告: ログに存在しない列があります: {', '.join(absent)}", file=sys.stderr)

        if args.format == "jsonl":
            write_jsonl(rows, args.output, args.columns)
        else:
            write_csv(rows, args.output, args.columns)
        print(f"完了: {len(rows)} 件を {args.output} に保存しました。")
        return 0
    except DownloadError as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
