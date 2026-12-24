# CI/CD パイプライン設計

## 目的と範囲

このプロジェクトは AWS 上の本番運用を行っていない。CI から無条件に AWS へデプロイするのではなく、変更を検証して SAM のリリース候補を作り、**同じ成果物**を別ジョブで検証するところまでを自動化する。AWS アカウント、アクセスキー、課金を必要としない。

## パイプライン

```mermaid
flowchart LR
  PR["PR / main push / 手動実行"] --> T["API・HTTP 回帰テスト"]
  PR --> B["Chromium 回帰テスト"]
  PR --> S["IaC・Python セキュリティ検査"]
  T --> P["SAM build / 成果物生成"]
  B --> P
  S --> P
  P --> V["同一成果物を取得・検証"]
  V --> C["リリース候補"]
```

| ジョブ | 目的 | 失敗時 |
|---|---|---|
| test | Python の単体・モックテストと Node.js の HTTP 503・GET 再開の回帰検証 | ビルドしない |
| browser | Chromium で実際のファイル選択・再選択・取得再開を検証 | ビルドしない。ログを保存 |
| security | cfn-lint、S3 公開禁止・IAM 認証・権限範囲などの独自契約テスト、Bandit | ビルドしない |
| package | SAM CLI でローカルビルドし、コミット SHA と SHA-256 を含む成果物を保存 | リリース検証しない |
| release-verification | 同じ実行の成果物を取得し、ソースとビルドの SHA、チェックサム、moto でのハンドラー実行 | リリース候補の検証失敗 |

main 宛ての PR、後続の変更を検証する improve/ci-release-gates 宛ての PR、main への push で起動する。並行実行は ref ごとに制御し、古い検証をキャンセルする。GitHub Actions の権限は読み取りのみとし、checkout の認証情報を保持しない。利用する Actions はコミット SHA で固定し、更新時は差分と参照先を確認して見直す。Python の検査・ビルドツールは直接依存のバージョンを固定している（推移依存は固定していない）。

## どのコミットを検証したか

[PR のイベント](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#pull_request)では `source.txt` が PR の head、`commit.txt` が実際にチェックアウトしたテスト用マージコミット（`GITHUB_SHA`）。成果物名には後者を使う。push と手動実行では両方が同じ SHA になる。ダウンロード後はアーカイブと両ファイルの SHA-256 を再計算し、両方のコミットをイベントの値と照合する。

## 検査範囲

- `cfn-lint` で構文と構造を検査する。`scripts/check_infra.py` はこのテンプレート専用。リソースの追加、型やプロパティ集合の変更、別のロール、Function URL、ルートや権限の追加には明示的な見直しを求める。リソース直下のキーは `Type` と `Properties`、および `Uploads` の指定済みの `DependsOn` に限る。SAM の埋め込み `Connectors` も追加権限を生成し得るため拒否する。安全な追加やリストの並べ替えでも失敗し得る。SAM 変換後の権限、外部ポリシーや AWS 側の設定までは評価しない。
- TTL 属性、入力の 1 日後の期限切れ、DLQ の保持設定（4 日）、受信上限（3 回）、アラーム、バッチサイズを検査する。キューの可視性タイムアウトは 120 秒に固定し、[Lambda の推奨値](https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-configure.html)に沿って関数タイムアウトの 6 倍以上を要求する。
- ビルド後のテンプレートの Handler と CodeUri を検査する。両パッケージを別プロセスで読み込み、合成入力で POST、GET、SQS 形式の通知を 2 回、結果の照会、同じキーの再送を実行する。S3 と DynamoDB は moto で模擬し、SDK の HTTP 送信を遮断する。AWS の配送、認証や実際のランタイム SDK は未検証。

## 回帰テストの例

- S3 の公開アクセス制御を一つ無効化すると IaC の独自検査は失敗する。
- API の IAM 認証を NONE に変えると検査は失敗する。
- S3 から SQS への通知で送信元アカウントの制限を削除すると検査は失敗する。
- ダウンロードしたアーカイブの内容が変わるとチェックサムの検証が失敗する。
- SAM 成果物に必要な Lambda モジュールが存在しないとスモークテストは失敗する。

チェックサムは転送・保管中の不整合を検出するものであり、成果物の署名や悪意ある生成者に対する真正性の保証ではない。独自 IaC 検査はこのデモの期待する構成を保つためのものであり、汎用的な IAM 評価や脆弱性診断ではない。

## 障害時の対応

1. Actions の失敗ジョブとログを確認し、該当する検証コマンドをローカルで再実行する。
2. 回帰が原因なら修正して PR に追加コミットする。環境障害の場合は再実行する。
3. 成果物は検証が通ったコミットからのみ作成する。古い成果物を再利用するときは SHA を確認する。
4. 本番環境が存在しないため、実際のロールバック操作は行わない。将来的に AWS へ展開する場合は、環境ごとの承認、OIDC の短時間資格情報、変更セットの確認、スモークテスト、アラームの設計を別途行う。

## ローカルでの再現

Python 3.12 と Node.js 24 を用意する。

```sh
python -m unittest discover -s tests -v
python -m tests.test_retry_http
python -m tests.test_retry_http --resume
```

セキュリティ検査と SAM CLI は依存関係が異なるため、別の仮想環境で実行する。

```sh
python -m venv .venv-security
. .venv-security/bin/activate
python -m pip install cfn-lint==1.64.0 bandit==1.9.4 PyYAML==6.0.5
cfn-lint template.yaml
python scripts/check_infra.py
python -m unittest scripts.test_check_infra -v
bandit -r app local.py -ll
deactivate

python -m venv .venv-sam
. .venv-sam/bin/activate
python -m pip install aws-sam-cli==1.175.0
SAM_CLI_TELEMETRY=0 sam build --template-file template.yaml --build-dir .aws-sam/build --no-cached
deactivate

python -m venv .venv-smoke
. .venv-smoke/bin/activate
python -m pip install boto3==1.45.7 'moto[dynamodb,s3]==5.2.7' PyYAML==6.0.5
python -m unittest scripts.test_verify_build -v
AWS_EC2_METADATA_DISABLED=true python scripts/verify_build.py .aws-sam/build
deactivate
```

CI は上記に加え、ブラウザー検証、アーカイブ生成、別ジョブでの成果物ダウンロード・検証を実行する。GitHub Actions の実行結果は [Actions](https://github.com/songyu0608/exam-import-cloud/actions) から確認できる。

参考: [GitHub Actions の安全な利用](https://docs.github.com/en/actions/reference/security/secure-use) ・ [SAM build](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/serverless-sam-cli-using-build.html)


## 初版のローカル検証（2026-12-23、検査拡張前）

| 項目 | 結果 |
|---|---|
| 既存 Python テスト | 34 件成功 |
| Node.js HTTP 503 / GET 再開 | 成功 |
| cfn-lint | 成功 |
| IaC 契約テスト（異常系を含む） | 6 件成功 |
| Bandit | 中・高重要度の指摘なし |
| SAM build | 成功。AWS SDK は Lambda ランタイム提供を想定 |
| 成果物のチェックサム・展開後のスモーク | 成功。改変したアーカイブと欠落モジュールは拒否 |
| Chromium | ローカル環境の実行ファイルが存在せず、公式バイナリの取得も HTTP 403 で失敗。新 CI での実行確認が必要 |
| AWS デプロイ | 未実施 |

ローカル検証の成功は GitHub Actions 上での成功を保証しない。新しいワークフローの実行結果は PR のチェックで確認する。
