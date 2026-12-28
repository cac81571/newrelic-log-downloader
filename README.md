# newrelic-log-downloader

New Relic のログを **NerdGraph API** で取得し、CSV（または JSON Lines）に保存する小さな Python ツールです。
Logs UI のエクスポートや通常の NRQL は 1 回あたり最大 5,000 件ですが、このツールは時間帯を自動で分割して取得するため、**5,000 件を超えるログもまとめて保存**できます。Data Plus は不要です。

## 必要なもの

- Python 3.9 以上（追加ライブラリのインストールは不要です）
- New Relic の **User API キー**（`NRAK-` で始まるキー）。ライセンスキー（ログ送信用）では使えません。

## API キーの準備

API キーは次の画面で作成できます（アカウントのリージョンに合わせて開いてください）。

- US: https://one.newrelic.com/api-keys
- EU: https://one.eu.newrelic.com/api-keys
- JP: https://one.jp.newrelic.com/api-keys

右上の **Create a key** から、Key type を **User** にして作成し、表示されたキーをコピーしてください。
作成済みのキーは画面から全文をコピーできないため、見当たらない場合は新しく作成してください。

### API キーとアカウント ID を環境変数に設定する（Windows）

PowerShell:

```powershell
$env:NEW_RELIC_API_KEY = "YOUR_NEW_RELIC_USER_API_KEY"
$env:NEW_RELIC_ACCOUNT_ID = "1234567"
```

コマンドプロンプト:

```bat
set NEW_RELIC_API_KEY=YOUR_NEW_RELIC_USER_API_KEY
set NEW_RELIC_ACCOUNT_ID=1234567
```

この設定はそのウィンドウを閉じると消えます。キーはスクリプトや設定ファイルには書かないでください。
アカウント ID は、API キーの画面や New Relic のアカウント一覧で確認できる数値です。

## 使い方

### コマンドラインで指定する場合

```powershell
python download_logs.py --start "2026-12-25 09:00:00" --end "2026-12-25 10:00:00" --where "service_name = 'my-app'" --output newrelic_logs.csv
```

### 設定ファイルで指定する場合

`config.example.json` をコピーして `config.json` を作り、内容を書き換えます。

```json
{
  "start": "2026-12-25 09:00:00",
  "end": "2026-12-25 10:00:00",
  "where": "service_name = 'my-app'",
  "region": "us",
  "output": "newrelic_logs.csv",
  "format": "csv"
}
```

実行するフォルダに `config.json` があれば、自動で読み込みます。

```powershell
python download_logs.py
```

別の名前の設定ファイルを使う場合は、`--config` で指定します。

```powershell
python download_logs.py --config other.json
```

コマンドラインで指定した項目は、設定ファイルの値より優先されます。

```powershell
python download_logs.py --end "2026-12-25 11:00:00"
```

### オプション

| オプション | 説明 |
| --- | --- |
| `--config` | 設定ファイル（JSON）のパス（省略時は `config.json` があれば読み込む） |
| `--start` | 開始日時。**この時刻を含みます**（必須） |
| `--end` | 終了日時。**この時刻は含みません**（必須） |
| `--where` | NRQL の WHERE 条件（省略可）。例: `"level = 'ERROR' AND service_name = 'my-app'"` |
| `--region` | `us`（既定）/ `eu` / `jp` |
| `--output` | 出力ファイル（既定: `newrelic_logs.csv`） |
| `--format` | `csv`（既定）/ `jsonl` |
| `--columns` | 出力する列をカンマ区切りで指定（省略時はすべての列）。例: `timestamp_jst,level,message` |

日時は `'2026-12-25 09:00:00'` や `'2026-12-25T09:00:00'` の形式で指定します。
タイムゾーンを書かない場合は **JST（+09:00）** として扱います。`'2026-12-25T00:00:00Z'` のようにオフセットを付けることもできます。

## 出力

- CSV は **BOM 付き UTF-8** なので、Excel でそのまま開いても文字化けしません。
- 時刻の昇順に並び、先頭の列は `timestamp_jst`（JST の日時、ミリ秒まで）です。
- ログごとに項目が違う場合も、すべての項目が列として出力されます。
- `--format jsonl` を指定すると、1 行 1 ログの JSON Lines 形式で保存します。

### 出力する列を指定する

`config.json` に `columns` を追加すると、指定した列だけをその順番で出力します。

```json
"columns": ["timestamp_jst", "level", "service_name", "message"]
```

- 列名にはログの項目名を使います。JST の日時は `timestamp_jst` です。
- その項目がないログでは、CSV は空欄、JSON Lines は `null` になります。
- どのログにもない列名を指定すると、警告を表示します。
- `columns` を省略すると、すべての列を出力します。

## 仕組みと注意点

- 最初に `SELECT count(*) FROM Log [WHERE ...] SINCE 開始 UNTIL 終了 TIMESERIES MAX` で時間帯ごとの件数を調べ、1 回あたり約 4,500 件になるように取得範囲を分けます。10 秒未満の期間では件数確認を省きます。
- `SELECT * FROM Log [WHERE ...] SINCE 開始 UNTIL 終了 LIMIT 5000` を実行します。
- 結果が 5,000 件だった時間帯は、上限で途中までしか返っていない可能性があるため、時間帯を半分に分けて取り直します。これを 5,000 件未満になるまで繰り返します。
- API を呼び出すたびに、取得中の時間帯、NRQL、件数、所要時間を表示します。API キーは表示しません。
- NRQL は SINCE の時刻を含み、UNTIL の時刻を含まないため、分割しても重複や抜けは起きません。内容が同じログが複数あっても、重複として削除せずそのまま残します。
- 1 ミリ秒の間に 5,000 件以上のログがある場合は、全件取得できないためエラーで停止します。その場合は `--where` で条件を絞ってください。
- 429（リクエスト過多）や 5xx エラー、一時的な通信エラーのときは、待ち時間を延ばしながら最大 5 回まで再試行します。
- GraphQL のエラー（NRQL の書き間違い、権限不足など）が返った場合は、内容を表示して終了します。
- プロキシを使う環境では、環境変数 `HTTPS_PROXY` を設定してください。

## テスト

API を呼ばずに、模擬データで 5,000 件を超える取得などを確認します。

```powershell
python -m unittest discover -s tests -v
```
