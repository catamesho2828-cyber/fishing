# 明石タイラバ釣果データベース

毎日 22:00（日本時間）に GitHub Actions が釣果と気象を集めて `data/db.json` に追記します。
`index.html` がカレンダー画面です。

## 収集元
| 船 | 取得元 | 備考 |
|---|---|---|
| 島虎丸（清和丸含む） | shimatoramaru.com の最新情報 | 記事タイトルの日付・便で判定 |
| 村由丸・ステイゴールド・恵比寿丸 | Muse が毎日20時に書くGoogleスプレッドシート「明石タイラバ釣果」 | Instagramの釣果。シート未設定時は船HPの埋め込み投稿で代替 |
| 村由丸 | 釣割の釣果ページ | シートと同じ便は自動で1件にまとめる |
| 天気・風 | 気象庁 神戸（10分値→1時間ごと、日別天気概況） | 観測値 |
| 波 | Open-Meteo Marine（明石海峡西の海上点） | 推計値 |

荒天判定: その日どの船も釣果がなく、5〜15時の最大瞬間風速が 13 m/s 以上 →「悪天候のため出船なし」。

## 初回セットアップ（1回だけ）
1. GitHub で新しいリポジトリ（例 `akashi-tairaba`、Public）を作り、このフォルダの中身を全部アップロード
2. Settings → Actions → General → Workflow permissions を **Read and write** にして保存
3. Googleスプレッドシート「明石タイラバ釣果」→ ファイル → 共有 → ウェブに公開 → シート1・CSV → 公開。出てきたURLを、GitHub の Settings → Secrets and variables → Actions → New repository secret に名前 `SHEET_CSV_URL` で登録
4. Actions タブ →「毎日の釣果収集」→ Run workflow → month に `2026-11` を入れて実行（波高の後埋めと動作確認）
5. （スマホで見たい場合）Settings → Pages → Branch を `main` / `/(root)` で保存 → 表示されたURLで閲覧

## PCへの同期
- 初回: `git clone https://github.com/ユーザー名/akashi-tairaba.git`
- 以降: Windows は `sync_windows.bat`、Mac は `sync_mac.command` をダブルクリック（最新を取得して画面を開く）
- 画面の「⟳ データ同期」ボタン: 設定欄に `https://raw.githubusercontent.com/ユーザー名/akashi-tairaba/main/data/db.json` を入れておくと、ボタン1つで最新化。「PCに保存」でJSONを保存

## 手直し
- 数値が取れなかった便は `data/db.json` を直接書き換えてOK（自動収集は手入力値を上書きしません）
- 船の追加: `collector/collect.py` の `jobs` に1行追加
