# session-resumer for Claude Code

Windows を再起動したあと、直前まで開いていた [Claude Code](https://docs.anthropic.com/en/docs/claude-code) のセッションを**一覧から選んで、クリックで**開き直す道具です。
再起動の前に何かをしておく必要はありません。裏で動く常駐が1分ごとに、動いているセッションを記録しています。

![再起動後に出る復元画面](docs/images/01_startup.png)

（写真は見本のデータで撮ったもので、任意の「連携アプリ」を設定した場合の表示です。設定しなければ「・連携」の印は出ず、ターミナルで使っていたものは「画面（1）」、バックグラウンドだったものは「窓なし（1）」と出ます）

> これは個人が作った非公式の道具で、Anthropic とは関係がありません。

## English (summary)

A small Windows tool that lets you reopen the [Claude Code](https://docs.anthropic.com/en/docs/claude-code) sessions you had running before a restart — **pick them from a list and click**.
Nothing needs to be done before restarting: a background process records the running sessions every minute.

> **Note:** the user interface and the detailed guide ([USAGE.md](USAGE.md)) are in Japanese.

- **A restore window appears when you log on.** Sessions that were running last time are pre-checked; one button reopens them all. If you do nothing, they are reopened automatically after 5 minutes (can be cancelled).
- **Reopened where they were.** Sessions used in a terminal are opened as tabs in one Windows Terminal window; sessions that ran without a window are started again without a window, in your desktop session (to use those, enable Claude Code's Remote Control so they appear in the session list on claude.ai).
- **Check before opening.** Selecting a row shows the working folder, permission mode, the last prompt and reply, and the exact command to be run.
- **No duplicates.** Sessions that are already running are skipped, or you are asked first.
- Sessions closed in the past 14 days can also be reopened from the list.

Requirements: Windows 11, Python 3.11+, `claude` on PATH, Windows Terminal (`wt.exe`, recommended; without it each session opens in its own console window), and Microsoft Edge WebView2 (a simpler tkinter window is used as a fallback).

```
git clone https://github.com/AgemameSutachi/session-resumer-for-claude-code.git
cd session-resumer-for-claude-code
python -m pip install -r requirements.txt
python resumer.py install      # register to start at logon, create a desktop shortcut, start now
python resumer.py gui          # open the restore window
python resumer.py list         # show candidates and the commands to be run (opens nothing)
python resumer.py uninstall    # undo install
```

`python` is the Python you installed the dependencies into (with a venv, use its `Scripts\python.exe`).
`install` needs no administrator rights. If you move the folder or recreate the venv later, run `install` again.
`uninstall` removes the logon task and the shortcut; the background process keeps running until you sign out (or end it in Task Manager: the `pythonw.exe` whose command line contains `resumer.py` and `daemon`). Its records and log stay in `%LOCALAPPDATA%\claude-session-resumer\` until you delete that folder.

**Caveats.** Claude Code has no public way to list sessions from outside, so this tool reads Claude Code's internal files (`~/.claude/sessions/*.json` and the conversation logs under `~/.claude/projects/`). An update to Claude Code may change them without notice; the background process writes a warning to its log when it suspects that (see the table in [内部のファイルに頼っている点](#内部のファイルに頼っている点) below). Nothing is sent over the network unless you configure the optional companion app.

License: [MIT](LICENSE)

---

## できること

- **ログオンすると復元画面が自動で出ます。** 前回動いていたセッションは最初からチェック済みで、ボタン1つで全部開き直せます。誰も押さなければ5分後に自動で開きます（勝手に再起動したとき用・止められます）。
- **元と同じ場所で開きます。** ターミナルで使っていたものは Windows Terminal の1つの窓にタブで並べ、画面を出さずに動かしていたもの（バックグラウンド）はデスクトップのセッションで画面を出さずに起こします（ログオフすると止まります）。画面を出さずに起こしたものは claude.ai のセッション一覧から操作するので、Claude Code の Remote Control（claude.ai から手元のセッションを操作する機能）を有効にしておいてください。
- **開く前に中身を確かめられます。** 行を選ぶと、作業フォルダ・権限モード・最後の依頼と返答・実際に打つコマンドが出ます。
- **二重に開きません。** いま動いているもの・同じ名前のものが動いているものは、開かないか、確かめてから開きます。
- 前回より前に閉じたもの（過去14日分）も一覧から開けます。

使い方の詳細（画面の見方・よくある操作・うまくいかないとき）は **[USAGE.md](USAGE.md)** にあります。

## 動く環境

| もの | 版・条件 |
|---|---|
| OS | Windows 11（Windows 10 は試していません） |
| Python | 3.11 以上（3.11.9 でテスト） |
| Claude Code | `claude` コマンドが PATH で呼べること |
| Windows Terminal | ターミナルのタブで開くときに使います（`wt.exe`）。無ければ1件ずつ別のコンソールの窓で開きます |
| Microsoft Edge WebView2 | 画面の表示に使います（Windows 11 には入っています）。使えないときは、簡素な予備の画面（tkinter）で開きます |
| Claude Code の Remote Control | 画面を出さずに動かしていたセッションを開き直すときだけ。開き直したものは claude.ai のセッション一覧から操作します |

## 導入

```
git clone https://github.com/AgemameSutachi/session-resumer-for-claude-code.git
cd session-resumer-for-claude-code
python -m pip install -r requirements.txt
python resumer.py install
```

`python` は依存を入れる Python です（venv を使うなら、その `Scripts\python.exe` で打ってください）。`install` は管理者権限なしで次の3つを行います。

- ログオン時に常駐が起動するよう、タスクスケジューラに登録する（登録できないときはスタートアップのショートカット）
- デスクトップに「Claudeセッション復元」のショートカットを作る
- 常駐をいま起動する

取り消すときは `python resumer.py uninstall` です（タスクとショートカットを外します）。
動いている常駐はサインアウトか再起動まで残ります。すぐ止めるときは、タスクマネージャーの「詳細」で（列の見出しを右クリック→「列の選択」で「コマンドライン」を足すと見分けられます）、コマンドラインに `resumer.py` と `daemon` を含む `pythonw.exe` を終了してください。記録・ログ・設定（`%LOCALAPPDATA%\claude-session-resumer\`）は残るので、要らなければそのフォルダを消してください。
導入したあとでフォルダを動かしたり venv を作り直したりしたときは、`install` を打ち直してください（登録は導入したときのパスを指しています）。
ログオン時の常駐は、タスクスケジューラのフォルダ `\session-resumer\` に登録します。以前の版は `\Claude\ClaudeSessionResumer` に登録していました。更新したあとも古いタスクのままで動きますが、`install` を打ち直すと、新しい場所へ登録できたあとで古いタスクを外します（新しい場所へ登録できなければ、古いタスクを残したまま、スタートアップのショートカットも作ります）。`uninstall` は新旧どちらの場所のタスクも外し、外せなかったものがあれば名前を出して知らせます。タスクスケジューラには空のフォルダが残ることがあります（害はありません）。

## コマンド

```
python resumer.py gui        # 復元画面を開く（デスクトップのショートカットと同じ）
python resumer.py gui --tk   # 予備の画面（tkinter）で開く。WebView2 が使えないとき
python resumer.py list       # 復元候補と、実際に打たれるコマンドを表示する（何も開かない）
python resumer.py restore    # 画面を出さず、前回動いていたものを全部開く
python resumer.py uninstall  # 導入を取り消す
```

## 仕組み

```
ログオン ─→ 常駐 ─1分ごと→ ~/.claude/sessions/*.json を読み、動いているセッションを記録
             └─ 起動した直後: 前回のログオンで最後に動いていて、いま動いていないものがあれば
                             → 復元画面を出す
復元画面 ─→ 選んだものを claude --resume <会話の ID> で開き直す
              ├ ターミナルで使っていたもの: Windows Terminal の1つの窓にタブで並べる
              └ 画面を出さずに動いていたもの: 窓を出さずにデスクトップのセッションで起こす（ログオフすると止まる）
```

- 「前回」はログオンごとに数えます（高速スタートアップで OS の起動時刻が変わらなくても区切れます）。
- 読むもの: Claude Code が書く `~/.claude/sessions/*.json`（動いているセッションの一覧）と、会話ログ（`~/.claude/projects/` の下。名前・最後の依頼・権限モードを読む）。**これらは Claude Code の公開の仕様ではない内部のファイル**なので、Claude Code の更新で形が変わると動かなくなることがあります（下の「内部のファイルに頼っている点」）。
- 書くもの: `%LOCALAPPDATA%\claude-session-resumer\` の下（記録 `state.json`・ログ `resumer.log` ほか）。`install` はタスクスケジューラの `\session-resumer\ClaudeSessionResumer` とデスクトップのショートカットを作ります。画面を出さずに起こす先が別の Windows セッションのときは、1回だけ走るタスクを一時的に登録し、終われば消します。
- 外へは何も送りません。任意の「連携アプリ」（[USAGE.md の8節](USAGE.md#8-連携アプリ任意)）を設定したときだけ、その URL（既定は同じ PC の `127.0.0.1`）へ HTTP で要求を送ります。

## 内部のファイルに頼っている点

Claude Code はセッションの一覧を外から読む公開の方法を持っていないので、この道具は Claude Code が自分のために書くファイルとプロセスの情報を読んでいます。どれも予告なく変わりえます。

| 読むもの | 使う項目 | 形が変わったときに起きること |
|---|---|---|
| `~/.claude/sessions/<pid>.json` | `pid`・`sessionId`・`procStart`（プロセスの起動時刻・FILETIME）・`cwd`・`kind`（`interactive` だけを復元する）・`name` | 動いているセッションを記録できず、**再起動の後に何も復元されない**（一番困る壊れ方） |
| 会話ログ `~/.claude/projects/<フォルダ>/<会話の ID>.jsonl` | 行の `type`（`custom-title`・`last-prompt`・`permission-mode`・`user`・`assistant`）と、その `customTitle`・`lastPrompt`・`permissionMode`・`cwd`・`timestamp`・`message.content` | 一覧の題名・最後の依頼と返答・権限モードが空になる。開くこと自体はできる |
| 動いている `claude.exe` のプロセス（psutil。自動更新で `claude.exe.old.<数字>` に改名された本体も含む） | 起動時刻・コマンドラインの `--resume`・`--name`・`--permission-mode`・`--model`・`--dangerously-skip-permissions`・`-p` | 権限モード等の引き継ぎが落ちる |
| `claude --resume <会話の ID>` | 開き直しに使う公開のコマンド | 開けなくなる（結果の欄に出る） |

一番困る壊れ方（記録が黙って空になる）は、常駐が見張っています。

- 見張ること: 2分より長く動いている Claude Code（`--resume` を付けずに新しく始めたもの等）が、`sessions/*.json` と1件も突き合わせられず記録から落ちていること。
- 出る所: ログ（`%LOCALAPPDATA%\claude-session-resumer\resumer.log`）に「**形が変わった恐れがあります**」と1度だけ。
- 自分で確かめる方法: Claude Code を更新した後、`python resumer.py list` の「実行中で除外: N 件」が、いま動いているセッションの数と合うか。0 件なら記録できていません（再起動の直後は、開いたばかりのものも数えるので 0 件にならないことがあります）。
- 例外: `CLAUDE_CONFIG_DIR` で別の置き場を使っているときも同じ警告になります。`kind` の値そのものが変わったときは非対話と見分けられず、警告は出ません。

（開発者向け）`trial_roles` という名前のモジュールが import できるときだけ働く、作者の環境向けの差し込み口があります。このリポジトリには含まれておらず、無ければ何もしません。

## テスト

```
python -m pip install -r requirements-dev.txt
python -m pytest
```

テストは本物の記録や設定を読み書きしないよう差し替えてあります。次の10本は飛ばされます（失敗ではありません）。

- 9本: 作者の環境向けの差し込み口（上の `trial_roles`）の試験。このリポジトリにはそのモジュールが無いので飛ばします。
- 1本: いまのログオンの識別値を実機で読む試験。サービスなど、デスクトップの無い Windows セッション（セッション0）で走らせたときだけ飛ばします。

## ライセンス

[MIT](LICENSE)
