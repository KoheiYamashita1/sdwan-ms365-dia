# sdwan-ms365-dia

Cisco Catalyst SD-WAN の **Policy Group（UX 2.0）** 向けに、Microsoft 365 宛ての通信をローカルでインターネットブレイクアウト（NAT DIA）させるための同期スクリプトです。

- Microsoft 365 IP Address and URL web service から IPv4 プレフィックスを取得し、SD-WAN Manager の policy-object に **data-prefix** として作成・更新します。
- URL（FQDN）は SD-WAN の **カスタムアプリケーション**（名前は必ず `-Custom` で終わる）と **app-list** として作成・更新します。
- 既存の Policy Group の Application Priority & SLA プロファイルで、宛先が data-prefix または app-list に一致したら **NAT VPN（`nat use-vpn 0`）** を行うルールを、専用の traffic policy（方向 `service`）として作るか、既存の traffic policy の先頭に追加します。
- **Web UI** で、vManage からの情報収集、MS365 データの取得と保存（日時管理・一覧・差分）、適用先と取り込む範囲の選択、今すぐ実行、定期実行の登録ができます。
- MS365 の取得と vManage への反映は**別々に実行できます**。インターネットに出られる PC で取得して保存し、vManage に届く PC で保存済みのデータを選んでデプロイできます。
- 対象ルータへの Policy Group の **preview とデプロイ**まで行い、タスクの完了を待ちます。
- 定期実行を前提にしています。Microsoft 側のバージョンと vManage 上の中身を比べて、**変化がなければ何もしません**。変化があれば更新して再デプロイします。

旧来の Centralized Policy（vSmart ポリシーの再アクティベート）方式ではなく、Policy Group 方式だけに対応します。

## Web UI

```sh
python3 -m ms365_dia --web      # http://127.0.0.1:8765/ を開く（.env が空でも起動します）
```

左のメニューの順に使います。

| ページ | 内容 |
| --- | --- |
| **1. 情報収集（vManage）** | 接続情報（URL・ユーザー・パスワード）を入力し、ログインを試してから `.env` に保存します。続けて vManage から Policy Group、関連付けられた WAN Edge、各 Policy Group の Traffic Policy（方向・VPN・ルール数）、Configuration Group のサービス VPN を集めます（読み取りのみ）。 |
| **2. MS365 取得・一覧** | Microsoft 365 の IP・URL を取得し、日時付きでこの PC に保存します。保存したデータの一覧（取得日時・最終確認・バージョン・件数・適用中かどうか）を表示し、削除もできます。 |
| **3. 差分** | 保存したデータ同士、または「適用中（前回デプロイした内容）」と比べます。今の取り込み範囲でデプロイした場合に増減する IP・URL と、Microsoft の公開データ全体の違い（アプリ・エンドポイントセットごとの追加・削除・IP/URL・区分の変更）を出します。 |
| **4. 設定適用** | 収集した情報から、Policy Group、適用するデバイス、ルールを入れる Traffic Policy（既存のものに追加、または専用のものを新規作成）を選びます。続けて取り込む範囲（すべて／アプリごとに IP と URL を ON/OFF）を選んで保存し、試行（書き込みなし）や名前の重複チェックができます。適用先と範囲は両方を検査してから、実行と同じロックを取って一緒に保存し、どちらかに誤りがあれば何も保存しません（実行中は保存できません。実行はロックを取ってから設定を読み直します）。名前の重複チェックは画面の入力値で確認し、保存はしません。 |
| **5. 今すぐ実行** | 使う MS365 データ（最新の保存済み、過去に取得したもの、その場で Microsoft から取得）を選び、試行・適用・強制再デプロイを実行します。ログはその場で流れ、すべての実行の記録（画面・CLI・定期実行）とログを見られます。 |
| **6. 定期実行** | 実行内容（MS365 を取得して適用／保存済みの最新データで適用／取得だけ）と間隔を選んで、OS のスケジューラ（macOS は launchd、Linux は systemd のユーザータイマー）に登録・解除します。状態・次回予定・前回の終了コード・ログの末尾を表示します。 |

### インターネットに出られる PC と vManage に届く PC が別のとき

MS365 の取得と vManage への接続は、別々の時間・別々の PC で行えます。

1. インターネットに出られる PC で「MS365 取得」（または `--fetch-only`、または定期実行の「取得だけ」）。
2. `state/snapshots/` フォルダを vManage に届く PC にコピーする。
3. vManage に届く PC で「差分」で内容を確かめ、「今すぐ実行」で使うデータを選んでデプロイ（または `--source latest`）。

同じ内容を取得した場合は新しいデータを作らず、最終確認日時だけを更新します。どのデータでデプロイしたかは state と実行の記録に残ります。古いデータを選べば、その時点の内容に戻せます。

### ルールを入れる Traffic Policy

NAT DIA のルールを入れられるのは、方向が `service` または `all` の Traffic Policy だけです（AAR・QoS 用の `tunnel` には入れられません）。また、同じ Application Priority プロファイルの中に、同じ VPN を対象にした `service` / `all` のポリシーは 1 つしか置けません。そのため 2 通りの方法があります。

| 方法（`TRAFFIC_POLICY_MODE`） | 内容 |
| --- | --- |
| **専用ポリシーを新規作成**（`dedicated`） | このツールだけが管理する Traffic Policy（方向 `service`）を作ります。中身はこのツールのルールだけで、手で変更しても次回上書きされます。 |
| **既存のポリシーに追加**（`existing`） | 選んだポリシーの先頭に、このツールのルール（シーケンス名 `ms365-dia`、`ms365-dia-urls`）を入れます。ほかのルールはそのまま残しますが、MS365 のルールが先に評価されるよう、全体の番号を 1, 11, 21, … に振り直します。このツールのルールはシーケンス名で見分けて入れ替えます。運用者が入れたルールの変更だけでは、このツールはデプロイしません。 |

### 取り込む範囲

| 取り込み方 | 内容 |
| --- | --- |
| **すべて取り込む** | Microsoft が公開する IPv4 プレフィックスと URL をすべて対象にします。新しいアプリが増えても自動で入ります。 |
| **一部だけ取り込む** | Microsoft の「サービスエリア名」（Exchange Online、SharePoint Online and OneDrive for Business、Microsoft Teams、Microsoft 365 Common and Office Online）ごと、さらにその中の区分（Optimize / Allow / Default）ごとに、**IP と URL を別々に ON/OFF** します。プレフィックス 1 行ごとではなく、アプリ単位です。 |

- 選択は `SELECTION_FILE`（既定 `config/selection.json`）に保存され、**CLI と定期実行も同じ選択を使います**。選択はエンドポイントセットの ID で保存されるので、どの日のデータを使っても同じ意味になります。
- 「一部だけ」で選んだあと、Microsoft に新しいアプリ（エンドポイントセット）が追加されると、画面で「新規」と表示されます。選んでいないものは自動では入りません。
- Microsoft がエンドポイントセットを IP なしで公開しているもの（Default の多く）は、URL だけを選べます。
- SD-WAN のカスタムアプリケーションは、先頭だけのワイルドカード（`*.example.com`）を受け付けます。`autodiscover.*.onmicrosoft.com` のように途中にワイルドカードがある URL は取り込めないので、除外してログに出します。
- 画面で選ぶ前（保存済みの選択がないとき）は、`.env` の `MS365_CATEGORIES` / `MS365_SERVICE_AREAS` で IP だけを選びます。

### カスタムアプリの名前

vManage に既にあるアプリ名と重複すると不具合になるため、次の対策をしています。

- 既定名は `MS365DIA-urls`。vManage に渡す名前は `MS365DIA-urls-Custom` です（`-Custom` は自動で付きます）。`CUSTOM_APP_NAME` で変えられます。
- 実行のたびに（試行でも）vManage の built-in アプリ一覧と既存のカスタムアプリを調べ、**built-in と同じ名前、またはこのツールが作っていない同名のカスタムアプリがあれば、何も書き込まずに止まります**。
- app-list・data-prefix・traffic policy も、このツールが作ったもの（説明文で判別）以外の同名オブジェクトは上書きしません。乗っ取りたいときだけ `ADOPT_EXISTING=true` にします。

### Web UI の安全面

- `127.0.0.1` などのループバックアドレスだけで待ち受けます（`WEB_HOST` にそれ以外を指定すると起動しません）。
- Host ヘッダの検査（DNS rebinding 対策）、リクエストごとの CSRF トークン、Origin の検査、本文サイズの上限、厳格な Content-Security-Policy を入れています。
- パスワードは `.env`（権限 600）に保存し、画面には返しません。接続先（ホスト・ポート）やユーザーを変えるときは、パスワードの再入力が必要です（保存済みのパスワードを別の接続先に送らないため）。ただし、同じマシンの他のユーザーは同じポートに接続できます。共用マシンでは使わないでください。
- 実行は同時に 1 件です。定期実行と重なった場合は、ロックで検出して画面に知らせます。

## 動作の流れ

```text
1. MS365 のバージョンを確認
   - その場で取得（--source live）: Microsoft の version API（clientrequestid は state に保存して再利用）
   - 保存済みデータ（--source latest / ID）: そのデータのバージョン
2. Policy Group、対象デバイス、既存の data-prefix / traffic policy を読み、書き込む前に検査する
   - サイト、Traffic Policy の有無・方向（service / all）・所有者（このツールが作ったものか）に問題があれば、何も書き込まずに止まる
3. 次のどれかに当てはまるときだけ endpoints を読む（その場で取得した場合は保存もする）
   - バージョンが変わった、または前回と違う保存済みデータを選んだ
   - 選択（取り込む範囲）が変わった
   - vManage 上の data-prefix やカスタムアプリが前回の値と違う（手動編集など）
4. data-prefix、カスタムアプリ、app-list、traffic policy を作成 / 更新（差分がなければ書き込まない）
   - 既存ポリシーに追加する方式では、このツールのシーケンスだけを入れ替え、番号を振り直す
   - URL だけが変わったときは、カスタムアプリの更新（SD-AVC が反映）だけで、**デプロイしません**
   - URL が同じでも、カスタムアプリの SD-AVC 状態が失敗なら登録し直し、処理中や状態が返らないときは反映を待つ（上限あり）。書き込んだあとは、明示的な成功（Created / Successfully Updated）を確認するまで次へ進まない
5. IP の集合やポリシーに変化があれば
   preview（対象デバイスと vSmart）→ デプロイ → 完了待ち
6. 成功したら state に指紋（プレフィックス・このツールのルール・対象機器）と、使った MS365 データの ID を記録
```

デプロイに失敗した場合は指紋を記録しないので、次回の実行でデプロイし直します。このツールが data-prefix などを書き換えた（手動編集を元に戻した場合を含む）あとでデプロイに失敗したときは、「自分の書き込みのデプロイ待ち」を対象機器と内容つきで state に残し、次回の実行で必ずデプロイします（成功したら消します）。ただし、次回の実行で接続先・Policy Group・対象デバイス・取り込む IP / URL・ポリシーの設定のどれかが変わっていたら、何も書き込まずに違いを示して止まります。元の設定に戻して実行するか、`--force`（画面では「強制再デプロイ」）で今の設定をデプロイして保留を捨ててください。デプロイ先は常に今回の対象デバイスだけです。他の人の変更だけで機器が最新でない場合は、自動ではデプロイしません。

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
- 専用ポリシーの場合、`SERVICE_VPNS` に指定するサービス VPN が Configuration Group に存在し、同じ Application Priority プロファイルの中に同じ VPN を方向 `service` / `all` で対象にする traffic policy が他にないこと（あると Manager が拒否します。その場合は既存ポリシーに追加する方式を使います）。
- Python 3.10 以降。外部パッケージは不要です（標準ライブラリのみ）。
- 実行ホストから `https://endpoints.office.com` と SD-WAN Manager に到達できること。Microsoft への通信は `HTTPS_PROXY` に従います。Manager への通信はプロキシを使いません。

## セットアップ

```sh
git clone <this repository>
cd sdwan-ms365-dia
cp sample.env .env
chmod 600 .env
python3 -m ms365_dia --web   # 画面で接続情報・適用先・取り込む範囲を設定（.env を手で編集してもよい）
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
| `TRAFFIC_POLICY_MODE` | | `dedicated` | `dedicated`（専用ポリシー）または `existing`（既存ポリシーに追加） |
| `SERVICE_VPNS` | 専用時 ○ | | 専用ポリシーの対象サービス VPN 名（例 `Corporate_Users`） |
| `RESTRICT_TO_TARGET_SITES` | | `true` | ルールを対象ルータのサイトだけに限定（Sites マッチ） |
| `PREFIX_LIST_NAME` | | `MS365_DIA_IPV4` | 作成する data-prefix 名 |
| `TRAFFIC_POLICY_NAME` | | `MS365_DIA` | 専用ポリシーの名前、または追加先の既存ポリシーの名前 |
| `CUSTOM_APP_NAME` | | `MS365DIA-urls` | URL 用カスタムアプリの名前（末尾に `-Custom` が付く） |
| `APP_LIST_NAME` | | `MS365DIA_urls_apps` | カスタムアプリを入れる app-list 名 |
| `ADOPT_EXISTING` | | `false` | このツールが作っていない同名オブジェクトを引き継ぐ |
| `SELECTION_FILE` | | `config/selection.json` | Web UI で保存する選択 |
| `WEB_HOST` / `WEB_PORT` | | `127.0.0.1` / `8765` | Web UI の待ち受け（ループバックのみ） |
| `NAT_FALLBACK` | | `true` | DIA が使えないとき overlay にフォールバック |
| `DIA_INTERFACES` | | | NAT DIA に使うインターフェース（空なら NAT 有効な全インターフェース） |
| `MS365_INSTANCE` | | `Worldwide` | `Worldwide` / `China` / `USGovDoD` / `USGovGCCHigh` |
| `MS365_CATEGORIES` | | `Optimize,Allow` | 選択を保存するまでの IP の選び方。`Default` を足すこともできる |
| `MS365_SERVICE_AREAS` | | すべて | 同上。`Common,Exchange,SharePoint,MicrosoftTeams`（旧名 `Skype` も可） |
| `MS365_TENANT` | | | テナント名（任意） |
| `EXTRA_PREFIXES` | | | 一緒に入れる IPv4 プレフィックス |
| `STATE_FILE` | | `state/ms365_dia_state.json` | 前回の状態。同じフォルダに保存した MS365 データ（`snapshots/`）、実行の記録、収集した vManage の情報も置きます |
| `OUTPUT_DIR` | | | preview の差分を保存するディレクトリ（空なら保存しない） |
| `DEPLOY_TIMEOUT` | | `1200` | デプロイ完了を待つ秒数 |

## 実行

```sh
python3 -m ms365_dia --web                 # Web UI
python3 -m ms365_dia --fetch-only          # MS365 を取得して保存するだけ（vManage に接続しない）
python3 -m ms365_dia --discover            # vManage から情報を集めて state/discovery.json に保存するだけ
python3 -m ms365_dia --dry-run             # 何が変わるかだけ表示（書き込みなし）
python3 -m ms365_dia                       # Microsoft から取得して作成・更新・デプロイ
python3 -m ms365_dia --source latest       # 保存済みの最新データでデプロイ（Microsoft に接続しない）
python3 -m ms365_dia --source 20261218T040534Z-2026113000   # 指定した保存済みデータでデプロイ
python3 -m ms365_dia --force               # 変化がなくてもデプロイ
python3 -m ms365_dia --env-file /etc/ms365-dia.env
```

終了コードは、0 が成功（変化なしを含む）、1 が API・デプロイの失敗、2 が設定エラーです。どの実行も `state/history.jsonl` と `state/runs/<実行 ID>.log` に記録され、Web UI の「今すぐ実行」で見られます。

## 定期実行

Web UI の「定期実行」から登録するのが簡単です（macOS: `~/Library/LaunchAgents/io.github.sdwan-ms365-dia.plist`、Linux: `~/.config/systemd/user/sdwan-ms365-dia.{service,timer}`）。間隔は 1・2・3・4・6・8・12・24 時間から選びます。Microsoft は version の確認を 1 時間に 1 回までとするよう推奨しています。出力は `logs/schedule.log` に追記されます。

手で登録する場合は `scheduling/` の雛形か、次のような cron を使います。

```cron
7 * * * * cd /opt/sdwan-ms365-dia && /usr/bin/python3 -m ms365_dia --trigger schedule >> logs/schedule.log 2>&1
```

実行中に次の実行が始まった場合は、ロックで検出してスキップします。

## 注意点

- **vSmart のポリシーは全サイト共通です。** 共用の Policy Group を一部のルータにだけデプロイしても、vSmart には Policy Group 全体の最新の内容が反映されます。そのため、Policy Group にほかの未デプロイの変更があると、それも一緒に出ます。初回は `--dry-run` のあと、`OUTPUT_DIR` に保存される preview の差分（特に vSmart 側）を確認してください。
- `RESTRICT_TO_TARGET_SITES=true` にすると、MS365 のルールは対象ルータのサイトにだけ適用されます（`data_service_..._SITE_<id>`）。
- IP は IPv4 のみです。IPv6 は扱いません。
- Microsoft が IP を公開しているのは Optimize と Allow だけです。Default（および IP を持たないエンドポイントセット）は URL だけが公開されているので、IP では DIA に載りません。URL を取り込むと載ります。
- URL 一致はアプリ識別（SD-AVC）に依存するため、通信が識別されるまでの間は一致しない場合があります（実機では未検証）。宛先 IP で一致する IP リストのほうが確実なので、IP が公開されているアプリは IP と URL の両方を入れるのを基本にしてください。
- このツールが管理するのは、`PREFIX_LIST_NAME`、`CUSTOM_APP_NAME`、`APP_LIST_NAME` と、専用ポリシーなら `TRAFFIC_POLICY_NAME`、既存ポリシーに追加する場合はその中のシーケンス `ms365-dia` / `ms365-dia-urls` だけです。手動で編集しても次回の実行で上書きされます。
- 既存ポリシーに追加する方式から専用ポリシーに切り替える（またはその逆の）場合、前の場所に残ったルールやポリシーは自動では消しません。画面に警告が出るので、vManage で外してください。
- 選択の結果が IP も URL も 0 件になったときは、空で更新せずにエラーで止まります。
- URL を選ばなくなった場合、traffic policy から URL のルールは外れますが、カスタムアプリと app-list は残ります（使われないだけです）。

## 元に戻す

1. 定期実行を止める。
2. SD-WAN Manager で、Application Priority プロファイルから `TRAFFIC_POLICY_NAME` の traffic policy を削除し（既存ポリシーに追加した場合は、その中のシーケンス `ms365-dia` / `ms365-dia-urls` を削除し）、Policy Group を対象ルータにデプロイする。
3. 不要なら policy-object から `PREFIX_LIST_NAME` の data-prefix と `APP_LIST_NAME` の app-list を、vManage の Custom Applications から `CUSTOM_APP_NAME-Custom` を削除する。
4. `STATE_FILE` を削除する（保存した MS365 データや実行の記録も消す場合は、そのフォルダごと削除する）。

## テスト

```sh
python3 -m unittest -v
```

テストは SD-WAN Manager と Microsoft の web service を模した偽物を使い、実機には接続しません。
