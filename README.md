# inventor-nastran MCP

Inventor Nastran 2026 のソルバ（`Nastran.exe`）を MCP から動かすサーバ。

- デッキを解くだけなら Inventor は起動不要
  - Nastran.exe 単体でライセンスが通る（ADLM）
- Inventor 側の解析設定（材料・メッシュ・拘束・荷重）も自動化できる
- 結果は OP2 で出して pyNastran で読む

## 動作環境

- OS
  - Windows（11 Home で確認）
  - Nastran.exe が Windows 専用のため
- Autodesk Inventor Nastran 2026
  - インストールと有効なライセンスが必要
  - 既定の場所：`C:\Program Files\Autodesk\Inventor Nastran 2026\Nastran`
  - 別の場所・別の版なら環境変数 `NASTRAN_DIR` で指定する
  - 確認したソルバの版：ADS NASTRAN 20.2.0.23
- Python
  - 3.14.4 で確認
- Python パッケージ
  - pywin32（Inventor の COM 操作）
  - mcp 2.x（1.x でも動くようにしてある）
  - pyNastran 1.4.1
  - numpy 2.3 系
    - 2.4 以降は pyNastran 1.4.1 が動かない
- MCP クライアント（stdio で起動するもの）
  - Claude Code：確認済み
  - Claude Desktop：設定例のみ（未確認）

## ツール

- `nastran_info`
  - ソルバの場所、既定 INI の主要設定
- `run_deck(deck_path, wait_seconds=600, op2=True, directives=[])`
  - デッキを解く
  - 結果はデッキと同じフォルダに出る（.OUT / .RSF / .OP2）
  - `op2=True` で `RSLTFILETYPE=NASTRANBINARY` を付ける
    - この場合 .FNO は出ない
  - `directives` で INI 指令を上書きできる
    - 例：`["NPROCESSORS=8"]`
  - 時間内に終わらなければ `job_id` を返す
- `job_status` / `list_jobs` / `cancel_job`
  - 長い解析の待ち・中止
- `deck_summary(deck_path)`
  - SOL、ケースコントロール、カード枚数、PARAM
- `find_decks(folder)`
  - .nas を新しい順に探す
- `results_summary(op2_path)`
  - 最大変位（節点）
  - 要素種別ごとの最大 von Mises
  - 固有振動数
  - SPC 反力の合計
- `query_results(op2_path, table, ids=[...])`
  - 指定した節点・要素の値

## Inventor 側の自動化

- `inventor_list_faces(part_path)`
  - 部品を開き、面ごとの Nastran 面 ID・面積・面上の点・法線・範囲を返す（mm）
  - 面 ID はメッシュを一度切るまで割り当てられないので、初回は既定設定でメッシュを切る
- `inventor_static_analysis(part_path, material, mesh_size_mm, constraints, loads, ...)`
  - 解析 1（線形静解析）に、材料・要素特性（ソリッド）・メッシュ・拘束・荷重を設定して解く
  - 既存の材料・要素特性・拘束・荷重は消して作り直す
  - 面は「面上の点（mm）」か面 ID で指定する
  - 荷重は力（面全体に合計 N）と圧力（MPa、正で面を押す）
  - `op2=True` で Inventor が書いたデッキを `FEA\mcp\` に複製し、OP2 付きで解き直して要約する
    - 結果は mm・N・MPa に換算する（Inventor のデッキは cm・dyn 系）

## 動的解析

- 共通の流れ
  - `inventor_prepare_model(part_path, material, mesh_size_mm, constraints)` で Inventor にモデルを作らせる
    - 材料・メッシュ・拘束だけを設定し、静解析デッキ（.nas）を書き出させる
    - 拘束した面が加振の基礎になる
  - 返ってきたデッキを、下の各ツールが動的解析用に書き換えて Nastran.exe で解く
    - 書き換えたデッキは `FEA\mcp\` に置く
  - 手で書いたデッキでも使える（拘束は SPC1 の set 1）
- `modal_analysis(deck_path, n_modes, f_max_hz)`
  - 固有値解析（SOL 103）
  - 固有振動数と、モードごとに主に動く方向（並進成分の割合）を返す
  - 有効質量は返さない（SOL 103 単独では出力されない）
    - `response_spectrum` の結果には含まれる
- `sine_vibration(deck_path, direction, profile_g, damping_ratio, response_points_mm)`
  - 正弦波の基礎加振（モード周波数応答、SOL 111）
  - 加振の与え方
    - 拘束した節点すべてを基礎として、X/Y/Z 方向に強制加速度を与える
    - SPCD と RLOAD1（TYPE=ACCE）を使う
  - `profile_g` は [[Hz, g（片振幅）], ...] で、点の間は線形補間する
  - 減衰は全モード一定の臨界減衰比（Q = 1/(2ζ)）
  - 返すもの
    - 全節点での最大応答（g）、その周波数・節点・伝達率
    - 最大変位（mm、絶対変位）
    - 指定点の加振方向の応答曲線
  - 応力の出力は未対応
- `random_vibration(deck_path, direction, psd_g2hz, damping_ratio, response_points_mm)`
  - ランダムの基礎加振
  - 計算の流れ
    - 1 g の単位加振で周波数応答（SOL 111）を解く
    - 応答 PSD = |H|² × 入力 PSD を積分して、節点ごとの RMS を出す
  - `psd_g2hz` は [[Hz, g²/Hz], ...] で、点の間は両対数で補間する
  - 固有振動数のまわりは周波数点を細かくしている（半値幅 2ζf の中に数点入る）
  - 返すもの
    - 入力 Grms
    - 最大応答 Grms（加振方向成分と 3 方向合成）
    - 最大変位 RMS（mm）
    - 指定点の Grms と応答 PSD 曲線
  - ソルバ自身のランダム応答出力（RANDPS）を使わない理由
    - OP2 の PSD テーブルを pyNastran で読めない
    - OP2 が数百 MB になる
  - ソルバの RMS とは一致を確認済み（下の検証）
- `response_spectrum(deck_path, direction, spectrum_g, damping_ratio, combination, f_max_hz, response_points_mm)`
  - 応答スペクトル解析（衝撃の SRS など）
  - `spectrum_g` は [[Hz, g], ...] で、点の間は両対数で補間する
    - 範囲外は端の値で一定
  - `damping_ratio` はスペクトルの減衰比（Q = 10 なら 0.05）
    - モード減衰も同じ値にする
  - `combination` はモード合成の方法：SRSS / ABS / NRL / CQC
  - 使うモードは、既定でスペクトルの上限周波数まで（`f_max_hz` / `n_modes` で変えられる）
  - 加振の与え方
    - Autodesk Nastran の応答スペクトル（`PARAM,SCRSPEC`）は SUPORT を要求する
    - 拘束節点を RBE2 で 1 点（基礎点）にまとめ、その点に大質量（CONM2）と SUPORT を置く（大質量法）
    - 基礎はほぼ動かないので、モードは固定基礎のものと一致する
    - 剛体モードは EIGRL の下限 0.1 Hz で除く
  - 返すもの
    - モードごとの振動数と有効質量比（.OUT から読む）
    - 最大加速度（g）、最大相対変位（mm）、最大 von Mises（MPa）
    - 指定点の応答
  - 応答はモード寄与の合成値で、符号はない
    - 加速度は基礎の剛体運動（ZPA）を含まない
- Inventor の API では動的解析の入力（加振・PSD・減衰）を指定できない
  - そのため Inventor にはメッシュと拘束だけを任せている

### 仕組み

- Inventor Nastran の自動化 API は `NINIlogic.InCadAddin.Run("<Load .../>")` 形式
  - Inventor のプロセス内でしか動かない
- そのため VB の iLogic ルールを生成し、iLogic の `RunExternalRule` で実行する
  - 実装は `inventor_bridge.py`
  - 実行中だけ iLogic の「アドイン DLL フォルダ」を Nastran の `In-CAD\System` に切り替え、終わったら戻す
- `RunAnalysis` は解析の終了を待たずに戻る
  - `InCAD\FEA\*.LOG` の `EXECUTION TERMINATED` を見て完了を判定する

### 初回の準備

- 生成したルールは `%LOCALAPPDATA%\nastran_mcp\rules` に置く
  - 置き場所は環境変数 `NASTRAN_MCP_RULE_DIR` で変えられる
- このフォルダを iLogic で信頼しないと、毎回セキュリティ警告で止まる
  - 初回の警告で「ルールを実行」を押す
  - 続く画面で「このフォルダ内のすべての外部ルールは安全であると仮定」を選ぶ

### 制限

- 部品（.ipt）だけに対応。アセンブリは未対応
- 解析の種類は解析 1（線形静解析）だけ
- 荷重・拘束の対象は面だけ
  - エッジ・頂点、重力・モーメントなどは未対応
- 部品は保存しない
  - Inventor Nastran の設定を残すなら Inventor で保存する
- `<ResultMaxDisplacement/>` は呼ぶとアドイン内部で例外になるので使わない
- 警告があると「解析が完了しました」ダイアログが出て自動処理が止まる
  - 実行中だけ次のレジストリ値を 0 にし、終わったら戻している
  - `HKCU\Software\Autodesk\Autodesk Inventor Nastran 2026\NEiCAD\Solution Settings\PromptForSolutionComplete`
- `<NewAnalysis/>` で作った解析は有効な解析になるが、中身が空のため実行しても何も出ない
  - 設定の前に解析 2〜5 を削除し、解析 1 を使う
- 2026 版の iLogic コマンド書式は Autodesk ヘルプによる
  - [iLogic Command Reference](https://help.autodesk.com/view/NINCAD/2026/ENU/?guid=GUID-8DAC709F-E247-464F-A625-37E685949F1F)
  - ヘルプと違う点
    - 要素特性の座標系は `CoodinateSystemID`（ヘルプの例の綴り）でないと不定値になる
    - 材料は `YoungsModulusTableID="0"` などを付けないと、未定義のテーブルを参照する

## 熱伝導解析

- 流れは動的解析と同じ
  - Inventor（`inventor_prepare_model`）か手書きの静解析デッキを、熱伝導用に書き換えて解く
  - 構造の拘束は使わない
- `heat_steady(deck_path, conductivity_w_mk, boundary_conditions, response_points_mm)`
  - 定常熱伝導
  - 放射が無ければ線形（LINEAR STEADY STATE HEAT TRANSFER）、あれば非線形（SOL 153）で解く
- `heat_transient(deck_path, conductivity_w_mk, specific_heat_j_kgk, boundary_conditions, end_time_s, dt_s, initial_c, output_every, response_points_mm)`
  - 非定常熱伝導（NONLINEAR TRANSIENT HEAT TRANSFER、SOL 159）
  - 時間刻みは固定（`dt_s`）、`output_every` ステップごとに出力する
  - 初期温度は全節点で `initial_c`
  - 時間変化を付けられる
    - 荷重（heat_flux / heat_load / heat_generation）に `time_profile`: [[s, 倍率], ...]（ヒータの ON/OFF など）
    - 温度固定の `value_c`、対流・放射の `ambient_c` の代わりに `profile_c`: [[s, ℃], ...]（シュラウド温度など）
    - 表の点の間は線形補間
  - 返すもの
    - 最終時刻の最高・最低温度
    - 全時刻での最高温度とその時刻
    - 指定点の温度履歴 [[s, ℃], ...]
  - 熱流束は返さない
    - 時刻 2 以降の熱流束の表を pyNastran が読めないので、出力させていない
- 入力は SI と ℃
  - デッキの単位（Inventor は cm・g・s）への換算はツールが行う
  - 密度はデッキの MAT1 のものを使う
- 境界条件（`boundary_conditions` の要素）
  - `temperature`：温度固定（TEMPBC）
  - `heat_flux`：熱流束 W/m²（QBDY1）
  - `heat_load`：面全体への熱量 W（面積で割って熱流束にする）
  - `convection`：対流（CONV・PCONV、熱伝達率は MAT4 の H）
  - `radiation`：周囲への放射（RADBC・RADM、PARAM SIGMA・TABS）
  - `cavity_radiation`：面どうしの放射（VIEW・VIEW3D・RADCAV・RADSET、下記）
  - `heat_generation`：全体の発熱 W または W/m³（QVOL）
- 面の選び方
  - 面は「面上の点（mm）」で指定する
  - 点に最も近い境界の要素面から、折れ角 `feature_angle_deg`（既定 45°）未満でつながる範囲を選ぶ
    - 平面・円筒面はひとまとまりになる
    - 接線でつながるフィレットは同じ面になる
  - 返り値の `area_mm2` で、選べた面積を確認する
- 面どうしの放射（`cavity_radiation`）
  - 例: `{"type": "cavity_radiation", "faces": [...], "emissivity": 0.8, "cavity": 1}`
  - 同じ `cavity`（既定 1）の面どうしで放射をやりとりする
    - 形態係数はソルバが計算する
    - 面ごとに別の条件にしてよい（放射率が違う面など）
    - `absorptivity`、`shadow`（遮蔽の計算、既定 true）も指定できる
  - 開口から抜ける分は 0 K（宇宙）へ
    - 周囲温度は取れない
    - 周囲が要るときは、囲う面（シュラウドなど）もモデルに入れて温度を固定する
  - 放射する側の向き
    - ソリッドは外向きに自動でそろえる
    - シェルは `facing_point_mm`（放射する側の点）で決める
  - 返り値の `view_factor_sum`
    - 面ごとの形態係数の和（最小・平均・最大）
    - 閉じたキャビティなら 1、1 未満は開口から抜ける分
    - 1.01 を超えると警告を返す（遮蔽のすり抜け）
    - .OUT の「面積×和」の列を、ツールが求めた面積で割って出す
      - 三角形の面では、ソルバの「和」の列が誤る（閉じたキャビティでも 0.5 などになる）
  - 熱収支に、開口から抜ける放射は入らない
  - 注意（ソルバの制限）
    - 第三の物体による遮蔽が不完全
      - 片面だけキャビティに入れた板は正しく遮る
      - 物体の表と裏を両方入れると、すり抜けが起きる
        - 表裏のメッシュがずれている場合: 遮られるはずの形態係数の約 17% が残る
        - 表裏のメッシュがそろっている場合（掃引メッシュ）: まったく遮らない
      - 閉じたキャビティなら `view_factor_sum` が 1 を超えるので気づける
    - 形態係数の表が .OUT に全部出る
      - 面の数の 2 乗に比例する（約 700 面で 25 MB）
      - キャビティに入れる面の要素は粗めにする
    - 定常では、キャビティ面から 0 K へのごく弱い放射（形態係数 1e-6）を自動で足している
      - キャビティ放射だけでつながる物体があると、反復が特異（E5049）になって止まる（E5076）ため
      - 結果への影響は 0.1 K 未満
- 返すもの
  - 境界条件ごとの面積と熱量
  - 最高・最低温度（節点と位置）、最大熱流束
  - 熱収支（温度固定面の出入りは残りから求める）
  - 指定点の温度
- 制限
  - 熱伝導率は温度によらず一定、等方性のみ
  - 面どうしの放射は上記の制限あり
  - シェルのモデルでは、面＝板の面になる
    - 端の辺を選べないので、辺の温度固定はできない
- 書式で注意した点
  - CHBDYG の RADMID は欄 7（MSC と同じ）
    - リファレンスの表の並びどおりに欄 6 に置くと、放射が効かずに発散する
  - SOL 名は `LINEAR STEADY STATE HEAT TRANSFER`
    - リファレンスにある `STEADY STATE HEAT TRANSFER` は認識されない
  - 非定常の初期温度は `IC = n`＋TEMPD
    - `TEMPERATURE(INITIAL)` は T2266（初期温度が無い）になる
  - TSTEPNL の NDT は t = 0 も 1 ステップに数える
    - そのため `end_time_s / dt_s − 1` にしている
  - 対流の周囲温度の時間変化（TEMPBC TRAN）は 1 ステップ遅れて効く
    - 表を dt だけ前にずらして打ち消している
  - 非定常の OP2 は時刻ごとに別の表になる
    - 読み込み時に時刻順に積み直している
  - CHBDYG の IVIEW（キャビティの VIEW）は欄 5
    - 表面は節点の右ねじの向き
  - キャビティの周囲の要素（RADCAV の ELEAMB、CHBDYP POINT）は使えない
    - キャビティ内の物体が周囲温度に張りつく
  - RADLST・RADMTX（形態係数の直接入力）はこのソルバに無い
  - 形態係数の計算が G3040（STATUS 7）で止まることがある
    - 向きの違う三角形の面どうしが、要素の大きさより近いとき
      - 例: Inventor の四面体メッシュの入り隅
    - VIEW3D で適応積分の再帰の上限を 8（既定）から 16 に上げて通している
    - VIEW3D の欄は MSC と違う（ICAVITY、MAXRU、MAXRO、MINRO、ITOL、ZTOL、VFDOUT）

## セットアップ

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m pip install --no-deps pyNastran==1.4.1
```

- Claude Code への登録（user スコープ）

```powershell
claude mcp add --scope user inventor-nastran -- C:\Github\nastran_mcp\.venv\Scripts\python.exe C:\Github\nastran_mcp\server.py
```

- Claude Desktop への登録
  - `%APPDATA%\Claude\claude_desktop_config.json` に追記する

```json
{
  "mcpServers": {
    "inventor-nastran": {
      "command": "C:\\Github\\nastran_mcp\\.venv\\Scripts\\python.exe",
      "args": ["C:\\Github\\nastran_mcp\\server.py"]
    }
  }
}
```

## 注意

- 単位系はデッキ任せ
  - サンプルは mm-N-t-s
- Autodesk の OP2 は MSC/NX と違う
  - pyNastran は `mode="autodesk"` で読む
  - 固有値テーブル（LAMA）が出ない
    - 振動数は固有ベクトルの `eigns` から換算している
- MCP クライアントが最小限の環境変数で起動すると、ライセンスエラー S1121 になる
  - `_child_env()` で Windows の標準変数を補っている
- 同じフォルダで同名のデッキを同時に解けない
- Autodesk のサインインが切れていると、ソルバは起動直後に黙って止まる
  - `WAITFORLICENSE=0` を付けてもエラーにならない
  - CPU 時間が増えないまま終わらなければ、Inventor などでサインインし直す
- ソルバの場所は環境変数 `NASTRAN_DIR` で変えられる

## 確認済み（examples）

- `inventor\make_block.py` で Inventor にブロックを作る
  - Al、100×20×10 mm
  - 解析の手順
    - 端面を固定し、先端面に −Z 方向 100 N をかける
    - 要素サイズ 3 mm、2 次 4 面体要素
  - 結果
    - 最大変位 0.288 mm（梁理論 0.290 mm）
    - 反力の合計 99.97 N
  - 上面に圧力 0.01 MPa を足した場合
    - 最大変位 0.310 mm（理論 0.312 mm）

- 同じブロックで動的解析（基礎は端面）
  - モード
    - 1 次 818.8 Hz（Z 曲げ、梁理論 816 Hz）
    - 2 次 1594 Hz（Y 曲げ）
  - 正弦波 Z 1 g、ζ = 0.02
    - 先端のピークは 818.6 Hz で 39.0 g
    - 理論値はモード寄与 1.566 × Q 25 ≈ 39.2
    - 20 Hz・0.5 g での基礎変位 0.311 mm（理論 0.3105 mm）

  - ランダム Z（20–80 Hz +3 dB/oct、80–800 Hz 0.04 g²/Hz、800–2000 Hz −4.5 dB/oct、7.33 Grms）、ζ = 0.02
    - 最大応答 54.41 Grms
      - ソルバ自身のランダム応答出力では 54.34 Grms（差 0.15%）
      - Miles の式でも約 56 Grms
    - 最大変位 RMS 0.19635 mm（ソルバの値と一致）
  - 応答スペクトル Z、SRSS
    - モードは固定基礎と一致（818.7 / 1594 / 4904 Hz）
    - Z の有効質量比は 1 次 61.1%、3 次 19.3%（梁理論 61.3%、18.8%）
    - 10 g 一定・ζ = 0.02 の場合
      - 先端 17.76 g（1 次と 3 次の寄与 1.566 と 0.839 の SRSS × 10 g）
      - 先端変位 0.00578 mm（1 次の理論 0.00580 mm）
    - 100 Hz 10 g → 2000 Hz 100 g → 10 kHz 100 g、ζ = 0.05 の場合
      - 先端 115.7 g（両対数補間での理論 115.1 g）

- 同じブロックで定常熱伝導（k = 167 W/(m·K)、端面 x = 0 を 20 ℃ に固定）
  - 先端面に 1000 W/m²
    - 先端 20.5988 ℃（理論 20.599 ℃）
  - 先端面で対流 h = 500 W/(m²·K)・周囲 100 ℃、全体に 2 W の発熱
    - 先端 40.737 ℃（1 次元の理論解 40.737 ℃）
  - 先端面で放射 ε = 0.8・周囲 500 ℃
    - 先端 29.478 ℃（理論 29.478 ℃）
- 同じブロックで非定常熱伝導（cp = 896 J/(kg·K)、ほぼ一様温度になる条件）
  - 全面で対流 h = 50 W/(m²·K)・周囲 20 ℃、全体に 2 W の発熱、dt = 5 s
    - 集中熱容量の解析解（τ = 151 s）との差 0.03 K 以内
  - 周囲温度を 20→80 ℃ に 150 s で上げ、発熱は 100 s で切る
    - 常微分方程式の厳密解との差 0.35 K 以内（時間刻みの誤差）
  - 端面の温度を 20→60 ℃ に 100 s で上げ、先端は宇宙空間へ放射（ε = 0.8）
    - 600 s 後の先端 59.66 ℃（放射損失を入れた定常値 59.666 ℃）

- `make_cavity_decks.py` で面どうしの放射を確かめる（条件はスクリプトの冒頭）
  - box.nas（閉じたキャビティ）
    - 立方体の中心 144.20 ℃
      - 面温度から厳密な式で求めた正味の放射 9.996 W（入力 10 W）
      - 一様温度とした理論値 144.23 ℃
    - 箱の壁の `view_factor_sum` が最大 1.29
      - 立方体の向こう側の壁どうしが、立方体をすり抜けて見えている（表裏がそろったメッシュ）
      - 壁はほぼ一様温度なので、結果への影響は小さい
    - 同じ箱を Inventor で作って解いた場合（メッシュ 10 mm、2 次四面体）
      - 立方体の中心 144.16 ℃
      - 立方体の面の `view_factor_sum` 0.997〜0.999
      - VIEW3D を入れる前は G3040 で止まっていた
  - plates.nas（遮蔽板）
    - 遮蔽板 C の下面だけ入れた場合
      - C 126.4 ℃（形態係数 0.857 からの理論 126.0 ℃）
      - B −68.3 ℃（完全に遮られた場合の理論 −68.2 ℃）
    - C の上面だけ入れた場合（以前は E5076 で止まった）
      - C −74.1 ℃、B −37.1 ℃（理論 −73.7 ℃、−36.8 ℃）
    - 同じ条件で非定常（cp = 900、dt = 200 s）
      - C は 126.4 ℃ に落ち着く
      - B の冷え方は常微分方程式の解との差 1 K 以内
  - shells.nas（シェル）
    - 形態係数の和 0.4153（平行な正方形の理論値 0.4153）
    - 上の板 106.6 ℃（節点の T⁴ の平均、理論 106.7 ℃）

- `make_plate.py` で片持ち板を作る
  - Al、100×20×1 mm、CQUAD4
- 静解析（先端に 10 N）
  - 先端たわみ 27.9 mm
    - 梁理論では 28.6 mm
  - 反力の合計 = 10 N、1000 N·mm
- モード解析
  - 1 次 83.5 Hz
    - 梁理論では 82.2 Hz
