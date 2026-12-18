# sdwan-ms365-dia

Cisco Catalyst SD-WAN の **Policy Group（UX 2.0）** 向けに、Microsoft 365 宛ての通信をローカルでインターネットブレイクアウト（NAT DIA）させるための同期スクリプトです。

- Microsoft 365 IP Address and URL web service から IPv4 プレフィックスを取得し、SD-WAN Manager の policy-object に **data-prefix** として作成・更新します。
- 既存の Policy Group の Application Priority & SLA プロファイルに、宛先がその data-prefix に一致したら **NAT VPN（`nat use-vpn 0`）** を行う traffic policy（方向 `service`）を作成・更新します。
- 対象ルータへの Policy Group の **preview とデプロイ**まで行い、タスクの完了を待ちます。
- 定期実行を前提にしています。Microsoft 側のバージョンと vManage 上の中身を比べて、**変化がなければ何もしません**。変化があれば更新して再デプロイします。

旧来の Centralized Policy（vSmart ポリシーの再アクティベート）方式ではなく、Policy Group 方式だけに対応します。

## 動作の流れ

```text
1. Microsoft の version API を確認（clientrequestid は state に保存して再利用）
2. Policy Group、対象デバイス、既存の data-prefix / traffic policy を読む
3. 次のどれかに当てはまるときだけ endpoints を取得
   - バージョンが変わった
   - 選択条件（カテゴリ等）が変わった
   - vManage 上の data-prefix が前回の値と違う（手動編集など）
   - data-prefix がまだない
4. data-prefix と traffic policy を作成 / 更新（差分がなければ書き込まない）
5. 前回のデプロイから変化があれば
   preview（対象デバイスと vSmart）→ デプロイ → 完了待ち
6. 成功したら state に指紋（プレフィックス・ポリシー・対象機器）を記録
```

デプロイに失敗した場合は指紋を記録しないので、次回の実行でデプロイし直します。

生成される vSmart 側の data-policy の例（`RESTRICT_TO_TARGET_SITES=true` のとき）:

```text
data-policy data_service_<AppPriorityProfile>_SITE_<site-id>
 vpn-list vpn_<ServiceVPN>
  sequence 1
   match
    destination-data-prefix-list MS365_DIA_IPV4
   action accept
    count ms365_dia
    nat use-vpn 0
    nat fallback
  default-action accept
```

## 前提条件

- SD-WAN Manager 20.15 以降（Policy Group 方式）。26.2 系で検証しています。
- 対象ルータがすでに Policy Group に関連付けられていること。このスクリプトは関連付けを変更しません。
- Policy Group に Application Priority & SLA プロファイルと policy-object プロファイルがあること。
- 対象ルータの Configuration Group で、トランスポート（VPN 0）のインターフェースの NAT が有効なこと。
- `SERVICE_VPNS` に指定するサービス VPN が Configuration Group に存在すること。
- 同じ Application Priority プロファイルの中に、同じ VPN を方向 `service` / `all` で対象にする traffic policy が他にないこと。あると Manager が拒否します。
- Python 3.10 以降。外部パッケージは不要です（標準ライブラリのみ）。
- 実行ホストから `https://endpoints.office.com` と SD-WAN Manager に到達できること。Microsoft への通信は `HTTPS_PROXY` に従います。Manager への通信はプロキシを使いません。

## セットアップ

```sh
git clone <this repository>
cd sdwan-ms365-dia
cp sample.env .env
chmod 600 .env
vi .env   # Manager の URL・認証情報・Policy Group・対象ルータなどを入れる
```

`.env` は `.gitignore` 済みです。認証情報は Git に入れないでください。プロセスの環境変数が `.env` より優先されるので、スケジューラ側から 1 項目だけ上書きすることもできます。

### 主な設定

| 変数 | 必須 | 既定値 | 説明 |
| --- | --- | --- | --- |
| `VMANAGE_URL` | ○ | | `https://host[:port]` |
| `VMANAGE_USERNAME` / `VMANAGE_PASSWORD` | ○ | | Manager の API ユーザー |
| `VMANAGE_VERIFY_SSL` | | `false` | 証明書エラーを無視する（自己署名向け）。`true` で検証 |
| `VMANAGE_CA_CERT` | | | 検証時に使う CA / 証明書 PEM |
| `POLICY_GROUP_NAME` | ○ | | 対象ルータが入っている Policy Group |
| `TARGET_DEVICES` | ○ | | ホスト名・system IP・UUID をカンマ区切り |
| `SERVICE_VPNS` | ○ | | Policy Group で使うサービス VPN 名（例 `Corporate_Users`） |
| `RESTRICT_TO_TARGET_SITES` | | `true` | ルールを対象ルータのサイトだけに限定（Sites マッチ） |
| `PREFIX_LIST_NAME` | | `MS365_DIA_IPV4` | 作成する data-prefix 名 |
| `TRAFFIC_POLICY_NAME` | | `MS365_DIA` | 作成する traffic policy 名 |
| `NAT_FALLBACK` | | `true` | DIA が使えないとき overlay にフォールバック |
| `DIA_INTERFACES` | | | NAT DIA に使うインターフェース（空なら NAT 有効な全インターフェース） |
| `MS365_INSTANCE` | | `Worldwide` | `Worldwide` / `China` / `USGovDoD` / `USGovGCCHigh` |
| `MS365_CATEGORIES` | | `Optimize,Allow` | `Default` を足すこともできる |
| `MS365_SERVICE_AREAS` | | すべて | `Common,Exchange,SharePoint,Skype` |
| `MS365_TENANT` | | | テナント名（任意） |
| `EXTRA_PREFIXES` | | | 一緒に入れる IPv4 プレフィックス |
| `STATE_FILE` | | `state/ms365_dia_state.json` | 前回の状態 |
| `OUTPUT_DIR` | | | preview の差分を保存するディレクトリ（空なら保存しない） |
| `DEPLOY_TIMEOUT` | | `1200` | デプロイ完了を待つ秒数 |

## 実行

```sh
python3 -m ms365_dia --dry-run   # 何が変わるかだけ表示（書き込みなし）
python3 -m ms365_dia             # 作成・更新・デプロイ
python3 -m ms365_dia --force     # Microsoft から取り直して必ずデプロイ
python3 -m ms365_dia --env-file /etc/ms365-dia.env
```

終了コードは、0 が成功（変化なしを含む）、1 が API・デプロイの失敗、2 が設定エラーです。

## 定期実行

Microsoft は version の確認を 1 時間に 1 回までとするよう推奨しています。`scheduling/` に雛形があります。

- macOS: `scheduling/com.example.ms365-dia.plist`（launchd、1 時間ごと）
- Linux: `scheduling/ms365-dia.service` と `scheduling/ms365-dia.timer`（systemd）
- cron の例:

  ```cron
  7 * * * * cd /opt/sdwan-ms365-dia && /usr/bin/python3 -m ms365_dia >> logs/ms365_dia.log 2>&1
  ```

実行中に次の実行が始まった場合は、ロックで検出してスキップします。

## 注意点

- **vSmart のポリシーは全サイト共通です。** 共用の Policy Group を一部のルータにだけデプロイしても、vSmart には Policy Group 全体の最新の内容が反映されます。そのため、Policy Group にほかの未デプロイの変更があると、それも一緒に出ます。初回は `--dry-run` のあと、`OUTPUT_DIR` に保存される preview の差分（特に vSmart 側）を確認してください。
- `RESTRICT_TO_TARGET_SITES=true` にすると、MS365 のルールは対象ルータのサイトにだけ適用されます（`data_service_..._SITE_<id>`）。
- 対象は IPv4 のみです。IPv6 と URL（FQDN）は扱いません。
- このツールが管理するのは、`PREFIX_LIST_NAME` と `TRAFFIC_POLICY_NAME` の 2 つのオブジェクトだけです。手動で編集しても次回の実行で上書きされます。
- 取得結果が 0 件になったときは、空のリストでは更新せずにエラーで止まります。

## 元に戻す

1. 定期実行を止める。
2. SD-WAN Manager で、Application Priority プロファイルから `TRAFFIC_POLICY_NAME` の traffic policy を削除し、Policy Group を対象ルータにデプロイする。
3. 不要なら policy-object から `PREFIX_LIST_NAME` の data-prefix を削除する。
4. `STATE_FILE` を削除する。

## テスト

```sh
python3 -m unittest -v
```

テストは SD-WAN Manager と Microsoft の web service を模した偽物を使い、実機には接続しません。
