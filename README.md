# sdwan-ms365-dia

Cisco Catalyst SD-WAN の **Policy Group（UX 2.0）** 向けに、Microsoft 365 宛ての通信をローカルでインターネットブレイクアウト（NAT DIA）させるための同期スクリプトです。

- Microsoft 365 IP Address and URL web service から IPv4 プレフィックスを取得し、SD-WAN Manager の policy-object に **data-prefix** として作成・更新します。
- URL（FQDN）は SD-WAN の **カスタムアプリケーション**（名前は必ず `-Custom` で終わる）と **app-list** として作成・更新します。
- 既存の Policy Group の Application Priority & SLA プロファイルに、宛先が data-prefix または app-list に一致したら **NAT VPN（`nat use-vpn 0`）** を行う traffic policy（方向 `service`）を作成・更新します。
- **何を取り込むかは Web UI で選べます**（すべて取り込む／アプリ名ごとに IP と URL を ON/OFF）。
- 対象ルータへの Policy Group の **preview とデプロイ**まで行い、タスクの完了を待ちます。
- 定期実行を前提にしています。Microsoft 側のバージョンと vManage 上の中身を比べて、**変化がなければ何もしません**。変化があれば更新して再デプロイします。

旧来の Centralized Policy（vSmart ポリシーの再アクティベート）方式ではなく、Policy Group 方式だけに対応します。

## 取り込む範囲の選び方（Web UI）

```sh
python3 -m ms365_dia --web      # http://127.0.0.1:8765/ を開く
```

| 取り込み方 | 内容 |
| --- | --- |
| **すべて取り込む** | Microsoft が公開する IPv4 プレフィックスと URL をすべて対象にします。新しいアプリが増えても自動で入ります。 |
| **一部だけ取り込む** | Microsoft の「サービスエリア名」（Exchange Online、SharePoint Online and OneDrive for Business、Microsoft Teams、Microsoft 365 Common and Office Online）ごと、さらにその中の区分（Optimize / Allow / Default）ごとに、**IP と URL を別々に ON/OFF** します。プレフィックス 1 行ごとではなく、アプリ単位です。 |

- 画面の下に、選択の結果（IPv4 プレフィックス件数・URL 件数・一覧）が出ます。
- 「試行」は何も書き込まず、変更内容だけをログに出します。「保存して適用」で vManage の更新とデプロイまで行います。
- 「名前の重複チェック」は vManage を読むだけで、作成予定の名前が既存のものと衝突しないかを確かめます。
- 選択は `SELECTION_FILE`（既定 `config/selection.json`）に保存され、**定期実行（CLI）も同じ選択を使います**。画面で選ぶ → 保存 → スケジューラが同じ内容で更新、という使い方です。
- 「一部だけ」で選んだあと、Microsoft に新しいアプリ（エンドポイントセット）が追加されると、画面で「新規」と表示されます。選んでいないものは自動では入りません。
- Microsoft がエンドポイントセットを IP なしで公開しているもの（Default の多く）は、URL だけを選べます。
- SD-WAN のカスタムアプリケーションは、先頭だけのワイルドカード（`*.example.com`）を受け付けます。`autodiscover.*.onmicrosoft.com` のように途中にワイルドカードがある URL は取り込めないので、除外してログに出します。
- 画面で選ぶ前（保存済みの選択がないとき）は、これまでどおり `.env` の `MS365_CATEGORIES` / `MS365_SERVICE_AREAS` で IP だけを選びます。

### カスタムアプリの名前

vManage に既にあるアプリ名と重複すると不具合になるため、次の対策をしています。

- 既定名は `MS365DIA-urls`。vManage に渡す名前は `MS365DIA-urls-Custom` です（`-Custom` は自動で付きます）。`CUSTOM_APP_NAME` で変えられます。
- 実行のたびに（試行でも）vManage の built-in アプリ一覧と既存のカスタムアプリを調べ、**built-in と同じ名前、またはこのツールが作っていない同名のカスタムアプリがあれば、何も書き込まずに止まります**。
- app-list・data-prefix・traffic policy も、このツールが作ったもの（説明文で判別）以外の同名オブジェクトは上書きしません。乗っ取りたいときだけ `ADOPT_EXISTING=true` にします。

### Web UI の安全面

- `127.0.0.1` などのループバックアドレスだけで待ち受けます（`WEB_HOST` にそれ以外を指定すると起動しません）。
- Host ヘッダの検査（DNS rebinding 対策）、リクエストごとの CSRF トークン、Origin の検査、本文サイズの上限、厳格な Content-Security-Policy を入れています。
- 認証情報は画面に出ません。ただし、同じマシンの他のユーザーは同じポートに接続できます。共用マシンでは使わないでください。
- 実行は同時に 1 件です。定期実行と重なった場合は、ロックで検出して画面に知らせます。

## 動作の流れ

```text
1. Microsoft の version API を確認（clientrequestid は state に保存して再利用）
2. Policy Group、対象デバイス、既存の data-prefix / traffic policy を読む
3. 次のどれかに当てはまるときだけ endpoints を取得
   - バージョンが変わった
   - 選択条件（カテゴリ等）が変わった
   - vManage 上の data-prefix が前回の値と違う（手動編集など）
   - data-prefix がまだない
4. data-prefix、カスタムアプリ、app-list、traffic policy を作成 / 更新（差分がなければ書き込まない）
   - URL だけが変わったときは、カスタムアプリの更新（SD-AVC が反映）だけで、**デプロイしません**
5. IP の集合やポリシーに変化があれば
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
  sequence 11
   match
    app-list MS365DIA_urls_apps
   action accept
    count ms365_dia_urls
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
| `CUSTOM_APP_NAME` | | `MS365DIA-urls` | URL 用カスタムアプリの名前（末尾に `-Custom` が付く） |
| `APP_LIST_NAME` | | `MS365DIA_urls_apps` | カスタムアプリを入れる app-list 名 |
| `ADOPT_EXISTING` | | `false` | このツールが作っていない同名オブジェクトを引き継ぐ |
| `SELECTION_FILE` | | `config/selection.json` | Web UI で保存する選択 |
| `WEB_HOST` / `WEB_PORT` | | `127.0.0.1` / `8765` | Web UI の待ち受け（ループバックのみ） |
| `NAT_FALLBACK` | | `true` | DIA が使えないとき overlay にフォールバック |
| `DIA_INTERFACES` | | | NAT DIA に使うインターフェース（空なら NAT 有効な全インターフェース） |
| `MS365_INSTANCE` | | `Worldwide` | `Worldwide` / `China` / `USGovDoD` / `USGovGCCHigh` |
| `MS365_CATEGORIES` | | `Optimize,Allow` | 選択を保存するまでの IP の選び方。`Default` を足すこともできる |
| `MS365_SERVICE_AREAS` | | すべて | 同上。`Common,Exchange,SharePoint,Skype` |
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
python3 -m ms365_dia --web       # 取り込む範囲を選ぶ Web UI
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
- IP は IPv4 のみです。IPv6 は扱いません。
- Microsoft が IP を公開しているのは Optimize と Allow だけです。Default（および IP を持たないエンドポイントセット）は URL だけが公開されているので、IP では DIA に載りません。URL を取り込むと載ります。
- URL 一致はアプリ識別（SD-AVC）に依存するため、通信が識別されるまでの間は一致しない場合があります（実機では未検証）。宛先 IP で一致する IP リストのほうが確実なので、IP が公開されているアプリは IP と URL の両方を入れるのを基本にしてください。
- このツールが管理するのは、`PREFIX_LIST_NAME`、`CUSTOM_APP_NAME`、`APP_LIST_NAME`、`TRAFFIC_POLICY_NAME` の 4 つのオブジェクトだけです。手動で編集しても次回の実行で上書きされます。
- 選択の結果が IP も URL も 0 件になったときは、空で更新せずにエラーで止まります。
- URL を選ばなくなった場合、traffic policy から URL のルールは外れますが、カスタムアプリと app-list は残ります（使われないだけです）。

## 元に戻す

1. 定期実行を止める。
2. SD-WAN Manager で、Application Priority プロファイルから `TRAFFIC_POLICY_NAME` の traffic policy を削除し、Policy Group を対象ルータにデプロイする。
3. 不要なら policy-object から `PREFIX_LIST_NAME` の data-prefix と `APP_LIST_NAME` の app-list を、vManage の Custom Applications から `CUSTOM_APP_NAME-Custom` を削除する。
4. `STATE_FILE` を削除する。

## テスト

```sh
python3 -m unittest -v
```

テストは SD-WAN Manager と Microsoft の web service を模した偽物を使い、実機には接続しません。
