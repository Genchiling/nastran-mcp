# inventor-nastran MCP

Inventor Nastran 2026 のソルバ（`Nastran.exe`）を MCP から動かすサーバ。

- Inventor は起動不要
  - Nastran.exe 単体でライセンスが通る（ADLM）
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
- ソルバの場所は環境変数 `NASTRAN_DIR` で変えられる

## 確認済み（examples）

- `make_plate.py` で片持ち板を作る
  - Al、100×20×1 mm、CQUAD4
- 静解析（先端に 10 N）
  - 先端たわみ 27.9 mm
    - 梁理論では 28.6 mm
  - 反力の合計 = 10 N、1000 N·mm
- モード解析
  - 1 次 83.5 Hz
    - 梁理論では 82.2 Hz
