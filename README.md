# sdwan-ms365-dia

Cisco Catalyst SD-WAN の **Policy Group（UX 2.0）** 向けに、Microsoft 365 宛ての通信をローカルでインターネットブレイクアウト（NAT DIA）させるための同期スクリプトです。

- Microsoft 365 IP Address and URL web service から IPv4 / IPv6 プレフィックスを取得し、SD-WAN Manager の policy-object に data-prefix（IPv4）と data-ipv6-prefix（IPv6）として作成・更新します。IPv6 を取り込むかどうかは選べます（既定は IPv4 のみ）。
- URL（FQDN）は SD-WAN のカスタムアプリケーション（名前は必ず `-Custom` で終わる）と app-list として作成・更新します。
- 宛先が data-prefix または app-list に一致したら NAT VPN（`nat use-vpn 0`）を行うルールを、既存の Policy Group の Application Priority & SLA プロファイルに入れます。入れ方は専用の traffic policy（方向 `service`）を作るか、既存の traffic policy の先頭に追加するかのどちらかです。
- Web UI で、vManage からの情報収集、MS365 データの取得と保存（日時管理・一覧・差分）、適用先と取り込む範囲の選択、今すぐ実行、定期実行の登録ができます。
- MS365 の取得と vManage への反映は別々に実行できます。インターネットに出られる PC で取得して保存し、vManage に届く PC で保存済みのデータを選んでデプロイできます。
- 対象ルータへの Policy Group の preview とデプロイまで行い、タスクの完了を待ちます。
- 定期実行を前提にしています。Microsoft 側のバージョンと vManage 上の中身を比べて、**変化がなければ何もしません**。変化があれば更新して再デプロイします。

旧来の Centralized Policy（vSmart ポリシーの再アクティベート）方式ではなく、Policy Group 方式だけに対応します。

<img src="docs/images/web-apply.png" alt="Web UI の設定適用ページ" width="900">

## Web UI

```sh
python3 -m ms365_dia --web      # http://127.0.0.1:8765/ を開く（.env が空でも起動します）
```

ブラウザだけで、接続情報の登録からデプロイ、定期実行の登録まで進められます。左のメニューは作業の順番どおりに並んでいます。メニューの下には、接続先・MS365 データ・設定・前回の実行・定期実行の状態がいつも表示されます。

> README の画面は、ダミーの接続先（`vmanage.example.com`）とデバイス名で動かしたものです。MS365 のデータは Microsoft の公開データです。

| ページ | できること |
| --- | --- |
| [1. 情報収集（vManage）](#1-情報収集vmanage) | 接続情報を登録し、Policy Group・デバイス・Traffic Policy を集める |
| [2. MS365 取得・一覧](#2-ms365-取得一覧) | Microsoft 365 の IP・URL を取得して日時付きで保存する |
| [3. 差分](#3-差分) | 取得したデータ同士、または適用中の内容と比べる |
| [4. 設定適用](#4-設定適用) | どこに（Policy Group・デバイス・Traffic Policy）、何を（アプリごとの IP / URL）入れるかを決めて保存する |
| [5. 今すぐ実行](#5-今すぐ実行) | 試行・適用・強制再デプロイを実行し、ログと実行の記録を見る |
| [6. 定期実行](#6-定期実行) | OS のスケジューラに登録・解除する |

#### 1. 情報収集（vManage）

<img src="docs/images/web-setup.png" alt="情報収集ページ: 接続情報の入力と、vManage から集めた Policy Group・WAN Edge・Traffic Policy の件数" width="900">

- SD-WAN Manager の URL・ユーザー・パスワードを入力すると、**ログインを試してから** `.env`（権限 600）に保存します。パスワードは画面に返しません。
- 「vManage から収集する」で、Policy Group、関連付けられた WAN Edge、各 Traffic Policy（方向・VPN・ルール数）、Configuration Group のサービス VPN を集めます。**読み取りだけ**で、vManage の設定は変えません。
- 接続情報の上の切り替えで、**専用コントローラ**（既定）と**クラウド版（共有）**を選べます。クラウド版では API トークンだけを入力します（[クラウド版コントローラ](#クラウド版コントローラ) を参照）。
- 集めた Policy Group ごとに、Traffic Policy の方向と「NAT DIA のルールを追加できるか（service / all か）」を一覧で確認できます。

#### 2. MS365 取得・一覧

<img src="docs/images/web-ms365.png" alt="MS365 取得・一覧ページ: 保存済みのデータの一覧と、最新・適用中の表示" width="900">

- 「Microsoft から取得」で IP・URL を取得し、この PC の `state/snapshots/` に日時付きで保存します。前回と同じ内容なら新しいデータは作らず、最終確認日時だけを更新します。
- 一覧には取得日時・最終確認・バージョン・アプリ / セット / IPv4 / IPv6 / URL の件数が並び、「最新」と「適用中」（前回デプロイに使ったデータ）に印が付きます。各行から差分ページへ移れます。

#### 3. 差分

<img src="docs/images/web-diff.png" alt="差分ページ: 今の選択でデプロイした場合に増減する URL と、Microsoft 公開データ全体のエンドポイントセットごとの違い" width="900">

- 比較元と比較先を選びます。比較元には「適用中（前回デプロイした内容）」も選べます。
- 今の選択でデプロイした場合の差: 今の取り込み範囲を両方のデータに当てはめ、デプロイで増える / 減る IPv4 / IPv6 プレフィックスと URL を緑 / 赤で出します。
- Microsoft 公開データ全体の差: 選択に関係なく、アプリとエンドポイントセットごとに、追加・削除・IP / URL・区分の変更を出します。新しいエンドポイントセットが増えていれば、「一部だけ取り込む」では自動で入らないことを知らせます。

#### 4. 設定適用

<img src="docs/images/web-apply.png" alt="設定適用ページの適用先: Policy Group、適用するデバイス、ルールを入れる Traffic Policy の選択" width="900">

**① 適用先**: 収集した情報から選びます。

- Policy Group（Application Priority プロファイルと policy-object プロファイルがあるもの）。
- 適用するデバイス。System IP・サイト・到達性に加えて、Policy Group が最新か、未反映の変更があるかも表示します。
- ルールを入れる Traffic Policy。方向が `tunnel` のポリシーは選べず、理由を表示します。既存の `service` / `all` のポリシーに追加するか、専用のポリシーを新規作成するかを選び、新規作成なら名前とサービス VPN も選びます。

<img src="docs/images/web-apply-scope.png" alt="設定適用ページの取り込む範囲: サービスエリアと区分ごとに IP と URL を別々に ON/OFF する表" width="900">

**② 取り込む範囲**: 「すべて取り込む」か「一部だけ取り込む」かを選びます。

- 「一部だけ」では、サービスエリア（Exchange Online、Microsoft Teams など）と区分（Optimize / Allow / Default）ごとに、**IP と URL を別々に ON/OFF** できます。各行の「表示」で、中身のプレフィックスや URL を確認できます。
- 取り込めない URL（途中にワイルドカードがあるもの）は、その旨を行ごとに表示します。追加のプレフィックス（IPv4 / IPv6）や URL も書き足せます。
- 「IPv6 プレフィックスも取り込む」を ON にすると、IP を ON にしたアプリの IPv6 プレフィックスも入ります（アプリごとの IP の ON/OFF は IPv4 と IPv6 で共通です）。
- 画面下には、今の選択で入る IPv4・IPv6（ON のとき）・URL の件数の見込みがいつも表示されます。

**③ 保存と確認**: 「適用先と範囲を保存」「名前の重複チェック（保存しない）」「保存して試行（変更しない）」の 3 つです。

- 適用先と範囲は**両方を検査してから一緒に保存**します。どちらかに誤りがあれば何も保存しません。実行と同じロックを取って保存するので、定期実行が保存途中の設定を読むことはありません（実行中は保存できません）。
- 名前の重複チェックは画面に入力した値でそのまま確認します。

#### 5. 今すぐ実行

<img src="docs/images/web-run.png" alt="今すぐ実行ページ: 実行する内容、使う MS365 データの選択、試行・今すぐ適用・強制再デプロイのボタン" width="900">

- 左に保存済みの設定（Policy Group、デバイス、ルールの追加先、取り込む範囲、接続先）をまとめて表示します。
- 使う MS365 データを、「最新の保存済みデータ」「過去に取得したデータ」「Microsoft から今取得」から選びます。古いデータを選べば、その時点の内容に戻せます。
- 「試行」（何も書き込まない）、「今すぐ適用」（変化があれば更新してデプロイ）、「強制再デプロイ」（変化がなくてもデプロイ）を選べます。デプロイ前には対象デバイスと vSmart の preview を必ず行います。ログはその場で流れます。

<img src="docs/images/web-run-history.png" alt="実行の記録: 画面・CLI・定期実行の実行ごとの内容、使ったデータ、結果、変更" width="700">

- 「実行の記録」には、画面・CLI・定期実行のすべての実行（MS365 取得と情報収集を含む）が残ります。起動元、使った MS365 データ、結果（成功 / 失敗 / デプロイしたか）、変更内容が並びます。

<img src="docs/images/web-run-log.png" alt="実行ログ: 選択したプレフィックス数、変更の予定、preview とデプロイの結果" width="900">

- 各行の「ログ」で、その実行の詳しいログ（選んだ件数、変更の予定、preview、デプロイの結果）を見られます。

#### 6. 定期実行

<img src="docs/images/web-schedule.png" alt="定期実行ページ: 登録の状態、実行する内容、間隔と実行する分" width="900">

- 実行する内容は「MS365 を取得して適用」「保存済みの最新データで適用」「MS365 の取得だけ」の 3 つから選びます。
- 間隔（1〜24 時間ごと）と実行する分を選んで、OS のスケジューラ（macOS は launchd、Linux は systemd のユーザータイマー）に登録・解除します。
- 状態・次回の予定・前回の終了コード・ログの末尾・定期実行の記録を表示します。定期実行は設定適用ページで保存した内容をそのまま使うので、設定を変えても登録し直す必要はありません。

### インターネットに出られる PC と vManage に届く PC が別のとき

MS365 の取得と vManage への接続は、別々の時間・別々の PC で行えます。

1. インターネットに出られる PC で MS365 のデータを取得する（画面の「MS365 取得」、`--fetch-only`、定期実行の「取得だけ」のどれか）。
2. `state/snapshots/` フォルダを vManage に届く PC にコピーする。
3. vManage に届く PC で、「差分」で内容を確かめてから、「今すぐ実行」で使うデータを選んでデプロイする（CLI なら `--source latest`）。

同じ内容を取得した場合は新しいデータを作らず、最終確認日時だけを更新します。どのデータでデプロイしたかは state と実行の記録に残ります。古いデータを選べば、その時点の内容に戻せます。

### ルールを入れる Traffic Policy

NAT DIA のルールを入れられるのは、方向が `service` または `all` の Traffic Policy だけです（AAR・QoS 用の `tunnel` には入れられません）。また、同じ Application Priority プロファイルの中に、同じ VPN を対象にした `service` / `all` のポリシーは 1 つしか置けません。そのため、ルールの入れ方は 2 通りあります。

| 方法（`TRAFFIC_POLICY_MODE`） | 内容 |
| --- | --- |
| 専用ポリシーを新規作成（`dedicated`） | このツールだけが管理する Traffic Policy（方向 `service`）を作ります。中身はこのツールのルールだけで、手で変更しても次回上書きされます。 |
| 既存のポリシーに追加（`existing`） | 選んだポリシーの先頭に、このツールのルール（シーケンス名 `ms365-dia`、`ms365-dia-urls`、IPv6 を取り込むときは `ms365-dia-ipv6`）を入れます。ほかのルールはそのまま残しますが、MS365 のルールが先に評価されるよう、全体の番号を 1, 11, 21, … に振り直します。このツールのルールはシーケンス名で見分けて入れ替えます。運用者が入れたルールの変更だけでは、このツールはデプロイしません。 |

### 取り込む範囲

| 取り込み方 | 内容 |
| --- | --- |
| すべて取り込む | Microsoft が公開する IPv4 プレフィックス（IPv6 を ON にしたときは IPv6 プレフィックスも）と URL をすべて対象にします。新しいアプリが増えても自動で入ります。 |
| 一部だけ取り込む | Microsoft の「サービスエリア名」（Exchange Online、SharePoint Online and OneDrive for Business、Microsoft Teams、Microsoft 365 Common and Office Online）ごと、さらにその中の区分（Optimize / Allow / Default）ごとに、IP と URL を別々に ON/OFF します。プレフィックス 1 行ごとではなく、アプリ単位です。 |

- 選択は `SELECTION_FILE`（既定 `config/selection.json`）に保存され、**CLI と定期実行も同じ選択を使います**。選択はエンドポイントセットの ID で保存されるので、どの日のデータを使っても同じ意味になります。
- 「一部だけ」で選んだあと、Microsoft に新しいアプリ（エンドポイントセット）が追加されると、画面で「新規」と表示されます。選んでいないものは自動では入りません。
- Microsoft がエンドポイントセットを IP なしで公開しているもの（Default の多く）は、URL だけを選べます。
- SD-WAN のカスタムアプリケーションは、先頭だけのワイルドカード（`*.example.com`）を受け付けます。`autodiscover.*.onmicrosoft.com` のように途中にワイルドカードがある URL は取り込めないので、除外してログに出します。
- 画面で選ぶ前（保存済みの選択がないとき）は、`.env` の `MS365_CATEGORIES` / `MS365_SERVICE_AREAS` で IP だけを選びます。IPv6 も入れるときは `INCLUDE_IPV6=true` にします。

### IPv6

- MS365 のデータは、IPv4 と IPv6 をいつも両方取得して保存します。IPv6 を使うかどうかは取り込む範囲の設定（画面の「IPv6 プレフィックスも取り込む」、保存前は `INCLUDE_IPV6`）で決めます。既定は OFF で、OFF のあいだは vManage に書き込む内容は IPv4 だけのときと変わりません。
- ON にすると、IPv6 プレフィックスを IPv4 とは別の data-ipv6-prefix（`IPV6_PREFIX_LIST_NAME`、既定 `MS365_DIA_IPV6`）に入れ、宛先がそれに一致したら NAT VPN を行うルール（シーケンス名 `ms365-dia-ipv6`、`sequenceIpType` は `ipv6`）を追加します。
- IPv6 に対応する前の版で保存したデータは、IPv6 を除いて取得したものです（一覧の IPv6 が「—」）。IPv6 を ON にしてこのデータでデプロイしようとすると、何も書き込まずに止まります。取得し直してください。
- OFF に戻すと IPv6 のルールは外れますが、data-ipv6-prefix は残ります（使われないだけです）。
- 既存ポリシーに追加する方式では、`ms365-dia-ipv6` という名前のルールでも、このツールが管理する IPv6 リストを参照しているものだけを自分のルールとして扱います。`IPV6_PREFIX_LIST_NAME` を変えても、前回使ったリストを state で覚えているので外せます。判断できないまま前回 IPv6 を適用していた場合は、何も書き込まずに止まります。その場合は、前の設定のまま IPv6 を OFF にして一度実行してから変えてください。
- 対象ルータで IPv6 の NAT DIA（NAT66）が使えること、トランスポート側に IPv6 のインターネット接続があることが前提です。IPv6 のルールは実機では未検証です。

### カスタムアプリの名前

vManage に既にあるアプリ名と重複すると不具合になるため、次の対策をしています。

- 既定の名前は `MS365DIA-urls` で、vManage に渡す名前は `MS365DIA-urls-Custom` です（`-Custom` は自動で付きます）。`CUSTOM_APP_NAME` で変えられます。
- 実行のたびに（試行でも）vManage の built-in アプリ一覧と既存のカスタムアプリを調べ、**built-in と同じ名前、またはこのツールが作っていない同名のカスタムアプリがあれば、何も書き込まずに止まります**。
- カスタムアプリを作るときは、作成を送る前に名前と URL を state に記録します。名前と URL が送った内容と一致するアプリの ID が分かった時点で、そのアプリを自分のものとして記録します。同じ名前でも URL が違うアプリは、自分のものとして扱いません。
- SD-AVC の反映待ちで時間切れになっても、次回の実行で続きから進めます。ID が分からないまま終わった場合は、名前と URL が送った内容と完全に一致するときだけ自分のものとして扱います。
- app-list・data-prefix・traffic policy も、このツールが作ったもの（説明文で判別）以外の同名オブジェクトは上書きしません。引き継ぎたいときだけ `ADOPT_EXISTING=true` にします。

### クラウド版コントローラ

シスコが運用する共有のコントローラ（Cloud-delivered Catalyst SD-WAN）には、ユーザー名とパスワードではなく API トークン（JWT）で接続します。手順は [Cisco SD-WAN Cloud（CDCS）コントローラと API](https://qiita.com/KoheiYamashita1/items/f177500d791f9a29e650) と同じです。

<img src="docs/images/web-setup-cloud.png" alt="接続情報でクラウド版（共有）を選び、API トークンを入力する画面" width="700">

1. SD-WAN Manager の右上のユーザー → My Profile → API token → Generate でトークンを発行する。
2. 画面の「接続情報」で「クラウド版（共有）」を選び、トークン（または表示された JSON 全体）を貼り付けて「接続テストして保存」を押す。`.env` で設定するなら `VMANAGE_LOGIN_MODE=cloud` と、`VMANAGE_API_TOKEN` または `VMANAGE_API_TOKEN_FILE` を書く。

- 組織名はトークンから読み取り、API ゲートウェイの場所は `ssp.sdwan.cisco.com` に問い合わせるので、どちらも入力は不要です。`VMANAGE_URL`・ユーザー名・パスワードは使いませんが、保存した値は残るので、いつでも専用コントローラに戻せます。
- 短い間隔でログインを繰り返すと失敗することがあるため、**前回のログインから 5 秒以上空けます**（画面・CLI・定期実行で共通）。失敗したときは 5・10・20 秒と間隔を延ばしてやり直します。トークンや組織名が無効と返ってきたときは、やり直さずに止まります。
- 実行中に認証が切れたときは、ログインし直して同じ呼び出しを 1 回だけ送り直します。API の呼び出しはレート制限（毎秒 5 件）に収まるよう間隔を空け、制限にかかったら待って送り直します。
- 証明書は必ず検証します（`VMANAGE_VERIFY_SSL` は使いません）。ゲートウェイはインターネット上にあるので、通信は `HTTPS_PROXY` に従います。
- 接続先を切り替えたら、「vManage から収集する」で集め直し、適用先を選び直してください。
- 20.18.5 のクラウド環境で、ログイン、情報収集、名前の重複チェック、試行（読み取りだけ）を確認しています。**書き込みとデプロイは未検証です。** シスコのガイドには「REST API を使用した NAT 構成はサポートされていません」とあるので、最初は検証環境で確かめてください。

### Web UI の安全面

- `127.0.0.1` などのループバックアドレスだけで待ち受けます（`WEB_HOST` にそれ以外を指定すると起動しません）。
- Host ヘッダの検査（DNS rebinding 対策）、リクエストごとの CSRF トークン、Origin の検査、本文サイズの上限、厳格な Content-Security-Policy を入れています。
- パスワードと API トークンは `.env`（権限 600）に保存し、画面には返しません。接続先（ホスト・ポート）やユーザーを変えるときは、パスワードの再入力が必要です（保存済みのパスワードを別の接続先に送らないため）。接続テストの間に別の画面で接続情報が変わった場合は、上書きせずに知らせます。ただし、同じマシンの他のユーザーは同じポートに接続できます。共用マシンでは使わないでください。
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
   - URL だけが変わったときは、カスタムアプリの更新（SD-AVC が反映）だけで、デプロイしない
   - URL が同じでも、カスタムアプリの SD-AVC 状態が失敗なら登録し直し、処理中や状態が返らないときは反映を待つ（上限あり）。書き込んだあとは、明示的な成功（Created / Successfully Updated）を確認するまで次へ進まない
5. IP の集合やポリシーに変化があれば
   preview（対象デバイスと vSmart）→ デプロイ → 完了待ち
6. 成功したら state に指紋（プレフィックス・このツールのルール・対象機器）と、使った MS365 データの ID を記録
```

デプロイに失敗した場合は指紋を記録しないので、次回の実行でデプロイし直します。

このツールが data-prefix などを書き換えた（手動編集を元に戻した場合を含む）あとでデプロイに失敗したときは、「自分の書き込みのデプロイ待ち」を対象機器と内容つきで state に残します。次回の実行は、この記録があれば必ずデプロイし、成功したら記録を消します。

ただし、次回の実行で接続先・Policy Group・対象デバイス・対象サイト（デバイスの所属サイトの変更を含む）・取り込む IP / URL・ポリシーの設定のどれかが変わっていたら、何も書き込まずに違いを示して止まります。その場合は、元の設定に戻して実行するか、`--force`（画面では「強制再デプロイ」）で今の設定をデプロイして保留を捨ててください。デプロイ先は常に今回の対象デバイスだけです。

他の人の変更だけで機器が最新でない場合は、自動ではデプロイしません。

次は生成される vSmart 側の data-policy の例です（`RESTRICT_TO_TARGET_SITES=true` のとき）。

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
- 実行ホストから `https://endpoints.office.com` と SD-WAN Manager に到達できること。Microsoft への通信は `HTTPS_PROXY` に従います。専用コントローラへの通信はプロキシを使いません（クラウド版は `HTTPS_PROXY` に従います）。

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
| `VMANAGE_LOGIN_MODE` | | `dedicated` | `dedicated`（専用コントローラ）または `cloud`（クラウド版） |
| `VMANAGE_API_TOKEN` / `VMANAGE_API_TOKEN_FILE` | クラウド版 ○ | | API トークン、またはそれを書いたファイル（両方あればトークンを優先） |
| `VMANAGE_URL` | 専用 ○ | | `https://host[:port]` |
| `VMANAGE_USERNAME` / `VMANAGE_PASSWORD` | 専用 ○ | | Manager の API ユーザー |
| `VMANAGE_VERIFY_SSL` | | `false` | 証明書エラーを無視する（自己署名向け）。`true` で検証 |
| `VMANAGE_CA_CERT` | | | 検証時に使う CA / 証明書 PEM |
| `POLICY_GROUP_NAME` | ○ | | 対象ルータが入っている Policy Group |
| `TARGET_DEVICES` | ○ | | ホスト名・system IP・UUID をカンマ区切り |
| `TRAFFIC_POLICY_MODE` | | `dedicated` | `dedicated`（専用ポリシー）または `existing`（既存ポリシーに追加） |
| `SERVICE_VPNS` | 専用時 ○ | | 専用ポリシーの対象サービス VPN 名（例 `Corporate_Users`） |
| `RESTRICT_TO_TARGET_SITES` | | `true` | ルールを対象ルータのサイトだけに限定（Sites マッチ） |
| `PREFIX_LIST_NAME` | | `MS365_DIA_IPV4` | 作成する data-prefix 名 |
| `IPV6_PREFIX_LIST_NAME` | | `MS365_DIA_IPV6` | IPv6 を取り込むときに作成する data-ipv6-prefix 名 |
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
| `EXTRA_PREFIXES` | | | 一緒に入れるプレフィックス（IPv6 は `INCLUDE_IPV6=true` のときだけ） |
| `INCLUDE_IPV6` | | `false` | 選択を保存するまでの設定。`true` で IPv6 プレフィックスも取り込む |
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
- IPv6 は取り込む範囲で ON にしたときだけ扱います（[IPv6](#ipv6) を参照）。
- Microsoft が IP を公開しているのは Optimize と Allow だけです。Default（および IP を持たないエンドポイントセット）は URL だけが公開されているので、IP では DIA に載りません。URL を取り込むと載ります。
- URL 一致はアプリ識別（SD-AVC）に依存するため、通信が識別されるまでの間は一致しない場合があります（実機では未検証）。宛先 IP で一致する IP リストのほうが確実なので、IP が公開されているアプリは IP と URL の両方を入れるのを基本にしてください。
- このツールが管理するのは、`PREFIX_LIST_NAME`、`IPV6_PREFIX_LIST_NAME`、`CUSTOM_APP_NAME`、`APP_LIST_NAME` と、専用ポリシーなら `TRAFFIC_POLICY_NAME`、既存ポリシーに追加する場合はその中のシーケンス `ms365-dia` / `ms365-dia-urls` / `ms365-dia-ipv6` だけです。手動で編集しても次回の実行で上書きされます。
- 既存ポリシーに追加する方式から専用ポリシーに切り替える（またはその逆の）場合、前の場所に残ったルールやポリシーは自動では消しません。画面に警告が出るので、vManage で外してください。
- 選択の結果が IP（IPv4 / IPv6）も URL も 0 件になったときは、空で更新せずにエラーで止まります。
- URL を選ばなくなった場合、traffic policy から URL のルールは外れますが、カスタムアプリと app-list は残ります（使われないだけです）。
- カスタムアプリの作成が SD-AVC の反映待ちで時間切れになり、アプリ ID も分からないまま終わった場合、次回は「名前と URL が送った内容と完全に一致するアプリ」を自分のものとして扱います。その間に他の人がまったく同じ名前・URL のアプリを作っていた場合は区別できません（作成タスク ID との照合は今後の改善事項です）。

## 元に戻す

1. 定期実行を止める。
2. SD-WAN Manager で、Application Priority プロファイルから `TRAFFIC_POLICY_NAME` の traffic policy を削除し（既存ポリシーに追加した場合は、その中のシーケンス `ms365-dia` / `ms365-dia-urls` / `ms365-dia-ipv6` を削除し）、Policy Group を対象ルータにデプロイする。
3. 不要なら policy-object から `PREFIX_LIST_NAME` の data-prefix、`IPV6_PREFIX_LIST_NAME` の data-ipv6-prefix、`APP_LIST_NAME` の app-list を、vManage の Custom Applications から `CUSTOM_APP_NAME-Custom` を削除する。
4. `STATE_FILE` を削除する（保存した MS365 データや実行の記録も消す場合は、そのフォルダごと削除する）。

## テスト

```sh
python3 -m unittest -v
```

テストは SD-WAN Manager と Microsoft の web service を模した偽物を使い、実機には接続しません。
