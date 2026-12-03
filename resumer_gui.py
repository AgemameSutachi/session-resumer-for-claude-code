"""復元画面（tkinter）。

一覧で ☑ を付けたセッションを「復元」ボタン1回で開く。行を選ぶと、
最後の依頼と返答・作業フォルダ・実際に打たれるコマンドを下に表示する。

言葉は「チェック」（☑）と「選択中の行」（青い行）で使い分ける。

操作:
    * ☑ の切り替え: 左端のクリック、スペースキー（ダブルクリックでは変わらない）
    * 区切りの行「前回の終了時に稼働」の ☑・「前回分をすべてチェック」: 前回分だけが対象
      （過去14日分まで一斉に開かないため）
    * 「この行だけ開く」: 選択中の行だけをすぐ開く
    * Enter（一覧か復元ボタンにフォーカスがあるとき）: チェックしたものを復元
    * 区切りの行「以前に終了したもの」をクリックすると、過去14日分を表示する
"""

from __future__ import annotations

import ctypes
import dataclasses
import math
import os
import subprocess
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

import resumer as r

CHECK_ON = "☑"
CHECK_OFF = "☐"
CHECK_NA = "－"
# 前回分の一部だけにチェック（同じ名前が稼働中のものを外した最初の状態など）。
# ☑ は「全部」と読まれるので、全部付いているときだけ使う（9回目の評価）
CHECK_PART = "▣"
CHECK_DONE = "✓"
FONT = ("Yu Gothic UI", 10)
FONT_BOLD = ("Yu Gothic UI", 11, "bold")
FONT_SEP = ("Yu Gothic UI", 10, "bold")
FONT_BIG = ("Yu Gothic UI", 12)
COLOR_OK = "#1b7f3b"
COLOR_NG = "#b00020"
COLOR_SUB = "#555"
COLOR_DONE = "#2e7d4f"
COLOR_NOTE = "#9a5b00"  # 注意（失敗ではない）。赤は「開けない」に使うので分ける
# 自動の復元の帯（画面のいちばん上）。注意の色の系統で、エラーの赤とは分ける
AUTO_BG = "#fff1cc"
AUTO_BG_URGENT = "#ffd98a"  # 残り30秒を切ったら少し濃くする
AUTO_FG_URGENT = "#c05600"  # 残り30秒を切ったときの数字（エラーの赤とは分ける）
AUTO_FG = "#7a4a00"
FONT_TIMER = ("Yu Gothic UI", 22, "bold")

# これより多く開こうとしたら、一度だけ確かめる
CONFIRM_OVER = 25

# ログオン時の画面が放置されたら、この秒数のあとで自動的に復元する（勝手に再起動した
# とき用。最初は3分にしたが、短すぎたので5分にした）
AUTO_RESTORE_SEC = 300
# 時間が来たとき動いているセッションを確かめられなかったら、この秒数のあとにやり直す
AUTO_RETRY_SEC = 30
AUTO_RETRY_MAX = 3

# 行の状態
# ふつうの行の状態は空欄にして、例外（赤字の理由・復元済み）だけが目立つようにする
ST_LAST = ""
# 同じ名前のセッションがいま動いている（この行そのものは動いていない）
ST_SAME = "同じ名前が稼働中"
ST_ENDED = ""
ST_DONE = "復元済み（実行中）"
ST_BUSY = "すでに実行中"
ST_PENDING = "起動を確認中"  # 時間切れ。遅れて起きている可能性がある

# 区切りの行（一覧のグループ見出し）
SEP_LAST = "__sep_last"
SEP_ENDED = "__sep_ended"


class Row:
    """一覧の1行ぶんの情報。

    loader があれば、info は会話ログの場所（path）だけを持つ仮のもので、末尾はまだ
    読んでいない。load() で読む（畳んだ「以前に終了したもの」の行は開くか選ぶまで読まない。
    行が数千あると全部読むのに数十秒かかるため）。読む前でも、開けるか（problem）は
    場所の有無だけで決まるので、読んだ後と変わらない。
    """

    def __init__(self, cand: r.Candidate, info: r.TranscriptInfo, loader=None):
        self.cand = cand
        self.rec = cand.record
        self.info = info
        # 会話ログの末尾を読む関数（None＝読み済み・読むものが無い）
        self._loader = loader if info.path else None
        # 末尾を読もうとして例外になった（一覧に「読めませんでした」と出す）
        self.read_error = False
        self.problem = ""
        if not info.path:
            self.problem = "会話ログがありません"
        elif not os.path.isdir(self.rec.get("cwd", "")):
            self.problem = "フォルダがありません"
        self.done = ""  # 開いた後の状態（ST_DONE / ST_BUSY）
        self.checked = cand.checked and not self.problem
        # 名前を付けずに開くか（update_buttons で、実際の起動と同じ判定 plan_args で決める）
        self.drops_name = False
        # 同じ名前のセッションがいま動いているか（同じ作業が二重に動くおそれ）
        self.name_running = False
        # 実際に渡す claude の引数（update_buttons で決める）
        self.args: list[str] = []
        # 1件だけ開くときは名前の扱いが一括と変わるか
        self.single_differs = False
        # 直前の復元で開けなかった理由（チェックは残し、もう一度押せば開き直せる）
        self.failed = ""
        # 開いた行の、開いたときの開き方（True＝連携アプリ経由・False＝従来・None＝まだ）。
        # 開いたあとは名前が使用中に数えられ、判定し直すと表示が変わってしまうため固定する
        self.opened_web: bool | None = None

    @property
    def how(self) -> str:
        """起こし方（Windows Terminal／画面を出さずにセッション0・1）。

        連携アプリ経由で再開するものは、画面を出さない起こし方として扱う（ボタン・
        待ちの案内・詳細欄の段を実際の動きに合わせるため）。
        """
        web = (
            self.opened_web
            if self.opened_web is not None
            else bool(r.web_route_key(self.rec, self.args or None))
        )
        if web:
            return r.HOW_HIDDEN0 if self.rec.get("win_session") == 0 else r.HOW_HIDDEN1
        return r.launch_how(self.rec)

    @property
    def loaded(self) -> bool:
        """会話ログの末尾を読んだか（読むものが無い行も True）。"""
        return self._loader is None

    def read_info(self):
        """会話ログの末尾を読んだ結果（TranscriptInfo か、読めなかった例外）を返す。

        行は変えない（裏のスレッドから呼んでよい。反映は apply を画面の側で呼ぶ）。
        読み済みの行は None。
        """
        loader = self._loader
        if loader is None:
            return None
        try:
            return loader()
        except Exception as e:
            r.log.exception(
                "会話ログを読めませんでした: %s", self.rec.get("session_id")
            )
            return e

    def apply(self, result) -> bool:
        """read_info の結果を行へ反映する。まだ読んでいなかった行なら True。

        場所は仮の info と同じ表から引くので、開けるか（problem）は変えない。
        読めなかったときは仮の info（場所だけ）のまま、読めなかった印を付ける。
        """
        if self._loader is None:
            return False
        self._loader = None
        if result is None or isinstance(result, BaseException):
            self.read_error = True
            return True
        if not result.path:
            # 読む間に消えた。開けるかの判定と食い違わないよう、場所だけは残す
            result.path = self.info.path
        self.info = result
        return True

    def load(self) -> bool:
        """会話ログの末尾をまだ読んでいなければ、その場で読む。読んだら True。"""
        if self._loader is None:
            return False
        return self.apply(self.read_info())

    @property
    def is_last(self) -> bool:
        return self.cand.group == r.GROUP_LAST

    @property
    def restorable(self) -> bool:
        return not self.problem and not self.done

    @property
    def last_time(self) -> float | None:
        """最後のやりとりの時刻（会話ログ）。無ければ常駐が最後に見た時刻。"""
        return self.info.last_time or self.rec.get("last_seen")

    def state_text(self) -> str:
        if self.done:
            return self.done
        if self.problem:
            return self.problem
        if self.failed:
            return "開けませんでした"
        if self.name_running:
            return ST_SAME
        if self.drops_name:
            return "名前なしで開く"
        return ST_LAST if self.is_last else ST_ENDED


# まだ会話ログを読んでいない行の「最後の会話」「最後の依頼」の表示
NOT_READ = "—"


# 読もうとして例外になった行の「最後の依頼」の表示
READ_FAILED = "（会話ログを読めませんでした）"
# 過去分を少しずつ読むとき、1回に読む上限（件数と秒。tkinter 版は画面のスレッドで読む）
READ_CHUNK_ROWS = 50
READ_CHUNK_SEC = 0.1


class TranscriptCache:
    """会話ログの場所の表と、読んだ結果の控え（画面ごとに1つ）。

    表（index）は読み込み直すとき・過去分を開くときに作り直す（新しい会話ログを拾う）。
    読んだ結果は (パス, 更新時刻, 大きさ) を鍵に控え、変わっていなければ読み直さない
    （過去分を開いたまま読み込み直す・前回分が無く最初から過去分を開く画面で、毎回
    全件を読み直さないため）。裏のスレッドからも呼ぶので、表と控えは鍵で守る
    （ファイルを読む間は鍵を持たない）。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.index = r.TranscriptIndex()
        self._done: dict[tuple, r.TranscriptInfo] = {}

    def renew(self) -> None:
        """場所の表を作り直す（控えは残す）。"""
        with self._lock:
            self.index = r.TranscriptIndex()

    def lookup(self, session_id: str, projects_dir: str):
        """(情報, 読み済みか)。控えがありファイルが変わっていなければ控えの写し（読み済み）、
        無ければ場所だけの仮の情報（末尾は読まない）。"""
        with self._lock:
            key = self.index.entry(session_id, projects_dir)
            hit = self._done.get(key) if key else None
        if hit is not None:
            return dataclasses.replace(hit), True
        return r.TranscriptInfo(path=key[0] if key else None), False

    def read(self, session_id: str, projects_dir: str) -> r.TranscriptInfo:
        """末尾を読む（控えがあり、ファイルが変わっていなければ控えの写しを返す）。"""
        with self._lock:
            index = self.index
            key = index.entry(session_id, projects_dir)
            hit = self._done.get(key) if key else None
        if hit is not None:
            return dataclasses.replace(hit)
        info = r.read_transcript(session_id, projects_dir, index)
        # 読めた結果だけ控える（読めなかったときは last_time が入らない）
        if key and info.path == key[0] and info.last_time is not None:
            with self._lock:
                self._done[key] = dataclasses.replace(info)
        return info


def build_row(cand: r.Candidate, cache: TranscriptCache | None) -> Row:
    """候補から一覧の行を作る（両方の画面の reload が使う）。

    本物の read_transcript なら、場所だけを表で引き、末尾は Row.load() か、過去分を
    開いたときの少しずつの読み（EndedReader）まで読まない。read_transcript が
    差し替えられている（試験・試しの台本）ときは、今までどおり
    ``read_transcript(session_id, projects_dir)`` の形で、その場で呼ぶ。
    """
    sid = cand.record["session_id"]
    pdir = r.record_projects_dir(cand.record)
    if cache is None or r.read_transcript is not r.REAL_READ_TRANSCRIPT:
        return Row(cand, r.read_transcript(sid, pdir))
    info, done = cache.lookup(sid, pdir)
    if done:
        return Row(cand, info)  # 控えから（ファイルは変わっていない）
    return Row(cand, info, loader=lambda: cache.read(sid, pdir))


def load_rows(rows) -> int:
    """行の会話ログの末尾をまだ読んでいなければ、その場で読む。読んだ数を返す。"""
    return sum(1 for x in rows if x is not None and x.load())


def rows_to_load_at_reload(rows: dict[str, Row], keep_ids: set[str]) -> list[Row]:
    """読み込み（reload）のときに、その場で末尾まで読む行。

    前回の終了時に稼働の行・チェックの付いた行・keep_ids（直前にチェックしていた・
    開けなかった・除外した・選んでいた等、読み込み直しの知らせや選択に名前・題名が
    出うる行）。過去分は、開いているときも EndedReader で少しずつ読む。
    """
    return [x for sid, x in rows.items() if x.is_last or x.checked or sid in keep_ids]


class EndedReader:
    """過去分の会話ログを少しずつ読む仕事。

    読む行は画面の側（鍵の中・画面のスレッド）で決めて渡す。read_some / run は行を
    変えずに読むだけ（裏のスレッドから呼んでよい）。読めた分は take() で取り出し、
    画面の側で Row.apply して表示を書き直す。stop() で途中でやめる（閉じる・畳む・
    読み込み直す）。
    """

    def __init__(self, rows: list[Row]):
        self.rows = list(rows)
        self.total = len(self.rows)
        self._pos = 0
        self._results: list[tuple[Row, object]] = []
        self._lock = threading.Lock()
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True

    @property
    def read_count(self) -> int:
        with self._lock:
            return self._pos

    def read_some(
        self, max_rows: int = READ_CHUNK_ROWS, max_sec: float = READ_CHUNK_SEC
    ) -> bool:
        """次の行を、件数か秒の上限まで読む。まだ残っていれば True。"""
        start = time.monotonic()
        for _ in range(max_rows):
            if self.stopped:
                return False
            with self._lock:
                if self._pos >= self.total:
                    return False
                row = self.rows[self._pos]
            result = row.read_info()
            with self._lock:
                self._results.append((row, result))
                self._pos += 1
            if time.monotonic() - start >= max_sec:
                break
        with self._lock:
            return not self.stopped and self._pos < self.total

    def run(self) -> None:
        """全部読むまで続ける（裏のスレッド用。stop() で途中でやめる）。"""
        self.read_some(max_rows=self.total, max_sec=float("inf"))

    def take(self) -> list[tuple[Row, object]]:
        """読めた分を取り出す。"""
        with self._lock:
            out, self._results = self._results, []
        return out

    @property
    def finished(self) -> bool:
        with self._lock:
            return self.stopped or (self._pos >= self.total and not self._results)

    def progress_text(self) -> str:
        return f"会話ログを読んでいます {self.read_count}/{self.total}"


def row_time_prompt(row: Row) -> tuple[str, str]:
    """一覧の「最後の会話」「最後の依頼」の列（まだ読んでいない行は「—」）。"""
    if row.read_error:
        return NOT_READ, READ_FAILED
    if not row.loaded:
        return NOT_READ, NOT_READ
    # 列の幅で切れても「…」が見える長さにする（Treeview は文字を省略しないため）
    prompt = one_line(row.info.last_user, 20) or "（依頼の記録なし）"
    return r.fmt_time(row.last_time), prompt


def short_folder(path: str) -> str:
    """フォルダを末尾2階層に縮める（先頭はどの行もほぼ同じで、見分けたいのは末尾）。"""
    parts = [p for p in path.replace("/", "\\").split("\\") if p]
    return "\\".join(parts[-2:]) if len(parts) > 2 else path


def one_line(text: str, limit: int) -> str:
    t = " ".join((text or "").split())
    return t if len(t) <= limit else t[:limit] + "…"


def head(text: str, limit: int = 200) -> str:
    """長い本文の先頭だけを残す（依頼は書き出しで何の話か分かる）。"""
    text = (text or "（記録なし）").strip()
    return text if len(text) <= limit else text[:limit] + " …"


def tail(text: str, limit: int = 200) -> str:
    """長い本文の末尾だけを残す（返答は結びに「どこまで進んだか」が書かれる）。

    文の途中から始まらないよう、切った位置の直後にある「。」か改行の後ろから出す。
    """
    text = (text or "（記録なし）").strip()
    if len(text) <= limit:
        return text
    cut = text[-limit:]
    for sep in ("\n", "。"):
        i = cut.find(sep)
        if 0 <= i < limit // 3:
            return "… " + cut[i + 1 :].lstrip()
    return "… " + cut


# 開く場所の言葉は、一覧・詳細欄・結果の文・説明文で同じものを使う（7回目の評価）
#   画面（1）: デスクトップの Windows Terminal のタブで開く
#   窓なし（1）: デスクトップ側で、画面を出さずに再開する（連携アプリが起こしていたもの）
#   裏（0）で動いていたものも、デスクトップからは窓なし（1）で再開する（普通の権限では
#   セッション0へ起こせない。10/10 実測。ログオフしないので違いは無い＝ユーザー判断）


#   連携アプリのプロジェクトの下にあるものは、連携アプリ経由で元のセッション番号のまま
#   画面を出さずに再開する（連携アプリが設定で有効なときだけ）。
#   連携アプリが応答しない・断ったときだけ、下の従来の開き方に戻す


def via_companion(rec: dict, args: list[str] | None = None) -> bool:
    """連携アプリ経由で再開する予定の記録か（本体の振り分けと同じ判定）。"""
    return bool(r.web_route_key(rec, args))


def where_text(
    rec: dict, args: list[str] | None = None, web: bool | None = None
) -> str:
    """一覧の「開く場所」（実際に開く場所）。連携アプリ経由は「・連携」を付けて見分ける。

    web: 開いた行は開いたときの開き方（None なら予定で判定）。
    """
    if via_companion(rec, args) if web is None else web:
        return "裏（0）・連携" if rec.get("win_session") == 0 else "窓なし（1）・連携"
    how = r.launch_how(rec)
    if how in (r.HOW_HIDDEN0, r.HOW_HIDDEN1):
        return "窓なし（1）"
    return "画面（1・旧記録）" if rec.get("win_session") is None else "画面（1）"


def where_long(
    rec: dict, args: list[str] | None = None, web: bool | None = None
) -> str:
    """詳細欄の要約行に出す、開く場所の言葉（web は where_text と同じ）。"""
    if via_companion(rec, args) if web is None else web:
        place = "裏（0）・連携" if rec.get("win_session") == 0 else "窓なし（1）・連携"
        # 連携アプリが応答しない・断ったときの戻り先を具体的に書く
        back = {
            r.HOW_TERMINAL: "Windows Terminal のタブ",
            r.HOW_HIDDEN0: "窓なし（1）",
            r.HOW_HIDDEN1: "窓なし（1）",
        }[r.launch_how(rec)]
        return (
            f"{place}：連携アプリ経由で画面を出さずに再開（claude.ai から操作・"
            f"/clear も送れる）。応答しない・断ったときは{back}で開く"
        )
    how = r.launch_how(rec)
    if how == r.HOW_HIDDEN0:
        return (
            "窓なし（1）：もとはバックグラウンド（裏・0）。デスクトップ側で画面を出さずに再開。"
            "claude.ai から操作"
        )
    if how == r.HOW_HIDDEN1:
        return "窓なし（1）：デスクトップ側で画面を出さずに再開。claude.ai から操作"
    if rec.get("win_session") is None:
        # 古い版の記録で Windows のセッション番号が無い。デスクトップ側として開く
        return "画面（1・旧記録）：Windows Terminal のタブで開く"
    return "画面（1）：Windows Terminal のタブで開く"


def permission_text(args: list[str]) -> str:
    """実際に渡す引数から、権限の扱いを言葉にする（詳細欄の表示と食い違わないため）。"""
    if "--dangerously-skip-permissions" in args:
        return "承認を省略（--dangerously-skip-permissions）"
    if "--permission-mode" in args:
        i = args.index("--permission-mode")
        mode = args[i + 1] if i + 1 < len(args) else ""
        return f"{mode}（--permission-mode）"
    return "既定（settings の defaultMode）"


class ResumerApp:
    def __init__(self, root: tk.Tk, startup: bool):
        self.root = root
        self.startup = startup
        self.rows: dict[str, Row] = {}
        self.ov: r.Overview | None = None
        self.show_ended: bool | None = None  # None = まだ決めていない（初回に決める）
        self.busy = False  # 復元の起動中か
        self.sync = False  # True なら起動をスレッドにしない（試験用）
        # 利用者が自分で付け外しした行（再読み込みでもその選択を引き継ぐのはこれだけ。
        # 触っていない行は、再読み込みのたびに最新の判定（同名が実行中など）に従う）
        self.touched: set[str] = set()
        # 「同じ名前が稼働中」の扱い（14回目の評価で単純にした）:
        #   * 判定は再読み込みのときだけ行う（画面に見えている状態＝判定）。付け外しの
        #     途中で決め直してチェックを黙って変えると、向きの取り違えや知らせの上書きが
        #     次々に起きたため（11〜14回目の評価）
        #   * 復元を押した時点で動いているものを取り直し、そのあいだに同じ名前が
        #     動き出した行があれば、確認の窓で尋ねる（fresh_same）
        # 再読み込みの時点で動いていた名前（直前に開かれた名前を含む）
        self.running_at_load: set[str] = set()
        # 同じ名前が稼働中と見えている行に、利用者がチェックを付けた（知ったうえで付けた）
        self.ack_same: set[str] = set()
        # この画面で開いた（確認中を含む）ものの名前。名前の重なり（名前なしで開く）の
        # 判定にだけ使う。再読み込みで消す（開いたものは動いている名前に入るため）
        self.opened_names: set[str] = set()
        # この画面で開いた（確認中を含む）セッション ID。押した時点で取り直すとき、
        # これらは「ほかで動き出したもの」に数えない（名前で除くと、外で同じ名前が
        # 動き出したのを見落としたため。15回目の評価）
        self.opened_sids: set[str] = set()
        # 復元のときに「同じ名前のもの以外を開く」で除外した行（詳細欄で理由を書き分ける）
        self.excluded_sids: set[str] = set()
        # 「この行だけ開く」を押した時点で取り直した、その行から見て使われている名前。
        # その行の引数と表示にだけ使う（一覧全体の判定 running_at_load に書き戻すと、
        # ほかの行の表示と引数が食い違ったため。18回目の評価）。再読み込みで消す
        self.row_taken: dict[str, set[str]] = {}
        # 再読み込みの時点で同じ名前が動いていた行（詳細欄で「そのため最初はチェックを
        # 外してあります」と言えるのはこの行だけ。19回目の評価）
        self.same_at_load: set[str] = set()
        # 再読み込みで外した行（詳細欄で「読み込み直したときに外しました」と書き分ける）
        self.unchecked_at_reload: set[str] = set()
        # この画面で実際に名前を渡して開いた名前（「この画面で開いたので外しました」と
        # 言えるのはこれだけ。名前なしで開いた行の元の名前は入れない。21回目の評価）
        self.passed_names: set[str] = set()
        self.lock = None  # 多重起動防止のハンドル（run_gui が渡す）
        self.hidden_busy = False  # 起動中に閉じられ、窓を隠して待っている
        # 確認の窓を開いている数。その間は一覧を作り直さない（窓が返した行が
        # 古い Row になり、利用者の選択が黙って捨てられるため。10回目の評価）
        self.modal = 0
        # 会話ログの場所の表と読んだ結果の控え・過去分を少しずつ読む仕事（after で進める）
        self.cache = TranscriptCache()
        self.reader: EndedReader | None = None
        self._read_after = None

        # 画面の拡大率（100% = 1.0）。ピクセル指定はすべてこれを掛ける
        self.k = k = max(1.0, root.winfo_fpixels("1i") / 96)

        root.title(r.APP_TITLE)
        # 拡大率の高いノート PC で画面より縦に長くならないよう、画面の高さに収める
        # 作業領域（タスクバーを除く）から、タイトルバーと枠を引いた高さに収め、
        # 上端に置く（下のボタン列がタスクバーの裏に隠れないように）
        area = work_area()
        if area:
            left, top, usable = area
            height = min(int(760 * k), max(int(480 * k), usable))
            # タスクバーが左にあっても潜らないよう、作業領域の左端から置く
            root.geometry(f"{int(1120 * k)}x{height}+{left + 40}+{top}")
        else:
            height = min(int(760 * k), root.winfo_screenheight() - 160)
            root.geometry(f"{int(1120 * k)}x{max(int(480 * k), height)}")
        root.minsize(int(780 * k), int(480 * k))
        style = ttk.Style(root)
        style.configure("Treeview", font=FONT, rowheight=int(24 * k))
        style.configure("Treeview.Heading", font=FONT)
        style.configure("Accent.TButton", font=FONT_BOLD, padding=(16, 6))
        # 帯の「自動で復元しない」。主ボタンと同じ強調にすると押すべきボタンが2つに見える
        style.configure("Band.TButton", font=FONT_BIG, padding=(12, 4))

        # ---- 上: 見出し・記録の状態・説明 ----
        top = ttk.Frame(root, padding=(12, 10, 12, 4))
        top.pack(fill="x")
        self.top = top  # 自動の復元の帯を、この上（画面のいちばん上）に差し込むため
        self.header = ttk.Label(
            top, text="", font=FONT_BOLD, wraplength=int(1000 * k), justify="left"
        )
        self.header.pack(anchor="w")
        status_row = ttk.Frame(top)
        status_row.pack(fill="x", pady=(2, 0))
        self.status = ttk.Label(status_row, text="", font=FONT)
        self.status.pack(side="left")
        self.start_btn = ttk.Button(
            status_row, text="記録を始める", command=self.start_daemon
        )
        self.subheader = ttk.Label(
            top, text="", font=FONT, foreground=COLOR_SUB, wraplength=int(1000 * k)
        )
        self.subheader.pack(anchor="w", pady=(2, 0))
        top.bind(
            "<Configure>",
            lambda e: (
                self.subheader.configure(wraplength=e.width - 24),
                self.header.configure(wraplength=e.width - 24),
            ),
        )

        # ---- 中: 一覧と詳細 ----
        # pack は下の結果・ボタン列のあと（高さが足りないとき、後から pack したものから
        # 削られる。ボタン列が丸ごと消えないよう、一覧は残った高さだけを使う。11回目の評価）
        self.mid = ttk.PanedWindow(root, orient="vertical")

        self.list_frame = ttk.Frame(self.mid)
        cols = ("check", "title", "where", "state", "time", "prompt", "cwd")
        self.tree = ttk.Treeview(
            self.list_frame,
            columns=cols,
            show="headings",
            selectmode="browse",
            height=5,  # 要求する高さを抑える（窓が大きければ広がる）
        )
        # 見出しの ☑ は置かない。前回分をまとめて切り替える ☑ は、区切りの行の左端にある
        # （一覧の最上部の ☑ は「全部」と読まれ、前回分だけの意味が伝わらないため）
        for col, text, width, stretch in (
            ("check", "", 40, False),
            ("title", "名前", 190, False),
            # Windows のセッション番号: 0 = 画面のないバックグラウンド、1 = デスクトップ。
            # 元と同じ側で起こす
            ("where", "開く場所", 110, False),
            ("state", "状態", 120, False),
            ("time", "最後の会話", 120, False),
            ("prompt", "最後の依頼", 300, True),
            ("cwd", "フォルダ", 230, True),
        ):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=int(width * k), stretch=stretch, anchor="w")
        self.tree.column("check", anchor="center")
        self.tree.tag_configure("ended", foreground="#666")
        self.tree.tag_configure("done", foreground=COLOR_DONE)
        self.tree.tag_configure("bad", foreground=COLOR_NG)
        self.tree.tag_configure("sep", font=FONT_SEP, background="#eef2f6")
        self.sb = ttk.Scrollbar(
            self.list_frame, orient="vertical", command=self.tree.yview
        )
        self.tree.configure(yscrollcommand=self.sb.set)
        self.empty = ttk.Label(
            self.list_frame, text="", font=FONT_BIG, anchor="center", justify="center"
        )
        self.mid.add(self.list_frame, weight=3)

        # 題は「選択中の行：名前」。チェックしていない行でも「復元される」と読めないように
        self.detail_frame = ttk.LabelFrame(self.mid, text="選択中の行", padding=6)
        self.detail = tk.Text(
            self.detail_frame, height=5, wrap="word", font=FONT, relief="flat"
        )
        dsb = ttk.Scrollbar(
            self.detail_frame, orient="vertical", command=self.detail.yview
        )
        self.detail.configure(yscrollcommand=dsb.set)
        dsb.pack(side="right", fill="y")
        self.detail.pack(fill="both", expand=True)
        self.detail.tag_configure("key", font=("Yu Gothic UI", 10, "bold"))
        self.detail.tag_configure("warn", foreground=COLOR_NG)
        self.detail.tag_configure("note", foreground=COLOR_NOTE)
        self.detail.configure(state="disabled")
        self.detail_shown = False

        # ---- 下: 結果の一文（独立した行）とボタン ----
        # 結果は複数行になりうる（裏で再開した案内・すでに動いていた・失敗）。
        # 窓の幅で折り返し、末尾の大事な文が見切れないようにする
        self.result = ttk.Label(
            root,
            text="",
            font=FONT,
            foreground=COLOR_OK,
            padding=(12, 6, 12, 0),
            wraplength=int(1000 * k),
            justify="left",
        )
        root.bind(
            "<Configure>",
            lambda e: (
                self.result.configure(wraplength=max(200, e.width - 40))
                if e.widget is root
                else None
            ),
            add="+",
        )
        bottom = ttk.Frame(root, padding=12)
        bottom.pack(side="bottom", fill="x")
        # 言葉は「チェック」（☑）と「選択中の行」（青い行）で使い分ける
        self.all_btn = ttk.Button(
            bottom, text="前回分をすべてチェック", command=self.select_last
        )
        self.none_btn = ttk.Button(
            bottom, text="チェックをすべて外す", command=self.select_none
        )
        self.reload_btn = ttk.Button(bottom, text="再読み込み", command=self.reload)
        # 1件だけ開くボタンは、主ボタン（復元）から離して左側に置く
        self.single_btn = ttk.Button(bottom, text="", command=self.restore_selected)
        self.close_btn = ttk.Button(bottom, text="閉じる", command=self.close)
        # Tk は pack した順に場所を配る。幅が足りないとき主ボタンが先に潰れないよう、
        # 右側（閉じる・復元）を先に pack する（10回目の評価）
        self.close_btn.pack(side="right")
        self.reload_btn.pack(side="left")
        self.restore_btn = ttk.Button(
            bottom, text="", style="Accent.TButton", command=self.restore_checked
        )
        self.show_ops(True)
        # ログオン時の画面だけ: 放置されたら自動で復元する残り時間。目に入るよう、
        # 画面のいちばん上に色付きの帯で出し、残り時間は大きな文字で毎秒減らす
        # （下の普通の文字では、減っていることに気づきにくかった）
        self.auto_frame = tk.Frame(root, bg=AUTO_BG, padx=int(14 * k), pady=int(8 * k))
        self.auto_time = tk.Label(
            self.auto_frame, text="", font=FONT_TIMER, fg=AUTO_FG, bg=AUTO_BG
        )
        self.auto_time.pack(side="left")
        self.auto_label = tk.Label(
            self.auto_frame,
            text="",
            font=FONT_BIG,
            fg=AUTO_FG,
            bg=AUTO_BG,
            justify="left",
        )
        self.auto_label.pack(side="left", padx=(int(10 * k), 0))
        # 止めるのは、このボタンか「閉じる」だけ（ほかの操作では止めない）。文のすぐ右に
        # 大きめに置く（右端の小さなボタンは文から遠かった。10/10 の評価）
        self.auto_btn = ttk.Button(
            self.auto_frame,
            text="自動で復元しない",
            style="Band.TButton",
            command=self.cancel_auto,
        )
        self.auto_btn.pack(side="left", padx=(int(18 * k), 0))
        self.auto_on = False
        self.auto_deadline = 0.0
        self.auto_tries = 0  # 動いているセッションを確かめられずにやり直した回数
        # 自動で押したときは、結果の文の先頭にそう書く（あとから戻った人が分かるように）
        self.auto_prefix = ""
        # 結果の文はボタン列のすぐ上（ボタン列のあとに side="bottom" で pack）。
        # 最後に一覧を pack し、残りの高さだけを使わせる
        self.mid.pack(fill="both", expand=True, padx=12)
        # 結果の文は、文があるときだけ出す（空でも1行分の場所を取っていた）

        self.tree.bind("<Button-1>", self.on_click)
        self.tree.bind("<Double-1>", self.on_double)
        self.tree.bind("<<TreeviewSelect>>", self.on_select)
        self.tree.bind("<space>", self.on_space)
        self.tree.bind("<Return>", self.on_return)
        self.restore_btn.bind("<Return>", lambda e: self.restore_checked())
        if not startup:
            # ログオン時の画面は、反射的な Esc で閉じてしまわないようにする
            root.bind("<Escape>", lambda e: self.close())
        root.protocol("WM_DELETE_WINDOW", self.close)

        self.reload()
        if startup:
            self.start_auto()

    # ---- 放置されたときの自動復元（ログオン時の画面だけ） -------------------

    def start_auto(self, seconds: float = AUTO_RESTORE_SEC) -> None:
        """ログオン時の画面は、一定時間後にチェックしたものを自動で復元する。

        画面を操作しても止めない（チェックを付け外ししたら、その時点のチェックで開く）。
        止めるのは「自動で復元しない」か「閉じる」を押したときだけ（2026-10-10 ユーザー
        指示「このアプリ操作して終了押さない限りは自動復元」「「自動で復元しない」ボタンは
        ほしい」）。残り時間は時計の補正に左右されない monotonic で数える（ログオン直後に
        時計が大きく補正されることがあるため。10/10 の評価）。
        """
        if not self.checked_rows():
            return
        self.auto_on = True
        self.auto_deadline = time.monotonic() + seconds
        self.auto_frame.pack(side="top", fill="x", before=self.top)
        self.tick_auto()

    def cancel_auto(self, quiet: bool = False) -> None:
        """自動の復元を終える（「自動で復元しない」・「閉じる」・自分で一括の復元を押した・
        時間が来た）。「自動で復元しない」で止めたときは、止めたことを結果の欄に残す。"""
        if not self.auto_on:
            return
        self.auto_on = False
        self.auto_frame.pack_forget()
        # 人が画面を見ている（止めた・押した）か、起動に移った。もう手前に固定しない
        self.release_topmost()
        if not quiet:
            n = len(self.checked_rows())
            msg = "自動の復元を止めました。" + (
                f"開くときは「チェックした {n} 件を復元」を押してください。"
                if n
                else "開くときはチェックを付けてから「復元」を押してください。"
            )
            if self.auto_tries:
                # やり直しの途中で止めた。手で押しても同じ失敗に当たりうることを伝える
                msg += (
                    f"（自動で {self.auto_tries} 回試しましたが、動いているセッションを"
                    "確かめられませんでした）"
                )
            before = self.result.cget("text")
            # 前の文の頭に付いた自動の印は、set_result がもう一度付けるので外しておく
            if self.auto_prefix and before.startswith(self.auto_prefix):
                before = before[len(self.auto_prefix) :]
            color = str(self.result.cget("foreground"))
            if not before:
                self.set_result(msg, COLOR_SUB)
            elif color == COLOR_NG:
                # 前の文が赤い案内なら、止めた文を先に置く（後ろに続けるとエラーに見える）
                self.set_result(msg + "\n" + before, color)
            else:
                self.set_result(before + "\n" + msg, color)

    def release_topmost(self) -> None:
        """ログオン時の画面の「常に手前」を外す（bring_to_front を参照）。

        手前に固定したままだと、復元で開いたターミナルの窓がこの画面の裏に出て、
        開いていないように見える（2026-10-14 の評価）。
        """
        try:
            self.root.attributes("-topmost", False)
        except tk.TclError:
            pass  # 窓がすでに壊されている

    def defer_auto(self) -> None:
        """確認の窓で「やめる」を選んだ直後に、時間切れで自動で押さないよう少し延ばす。"""
        if self.auto_on:
            self.auto_deadline = max(self.auto_deadline, time.monotonic() + 30)

    def auto_text(self, left: int) -> None:
        """帯の残り時間と文を書く（ボタンの件数と食い違わないよう、チェックが変わるたびにも
        呼ぶ）。"""
        if not self.auto_on:
            return
        n = len(self.checked_rows())
        self.auto_time.configure(text=f"{left // 60}:{left % 60:02d}")
        self.auto_label.configure(
            text=(
                (
                    # やり直しの途中（「5分あったはず」と戸惑わないよう、そう書く）
                    f"後にもう一度押します（動いているセッションを確かめられなかったため。"
                    f"{self.auto_tries + 1} 回目）。\n"
                    if self.auto_tries
                    else f"後に「チェックした {n} 件を復元」を自動で押します。\n"
                )
                + "止めるときは右の「自動で復元しない」か、「閉じる」を押してください。"
                if n
                else "チェックが無いので、時間が来ても何も開きません。\n"
                "チェックを付ければ、時間が来たときのチェックで開きます。"
            )
        )
        # 残りわずかになったら帯の色を濃くする（見た目でも近いことが分かるように）
        urgent = left <= 30
        bg = AUTO_BG_URGENT if urgent else AUTO_BG
        for w in (self.auto_frame, self.auto_time, self.auto_label):
            w.configure(bg=bg)
        self.auto_time.configure(fg=AUTO_FG_URGENT if urgent else AUTO_FG)

    def auto_left(self) -> int:
        """残り秒数（切り上げ。5:00 から始まり、0:01 の次に押す）。"""
        return math.ceil(self.auto_deadline - time.monotonic())

    def tick_auto(self) -> None:
        if not self.auto_on:
            return
        remaining = self.auto_deadline - time.monotonic()
        left = math.ceil(remaining)
        if left <= 0:
            if self.busy or self.modal:
                # 起動の途中・確認やエラーの窓を出している間は押さない。終わってから押す
                self.root.after(1000, self.tick_auto)
                return
            n = len(self.checked_rows())
            self.cancel_auto(quiet=True)
            if n:
                r.log.info("時間が来たので、自動で %d 件を復元します", n)
                self.restore_checked(auto=True)
            else:
                self.set_result(
                    "時間が来ましたが、チェックが無かったので何も開いていません。",
                    COLOR_SUB,
                )
            return
        self.auto_text(left)
        # 次に表示が変わる瞬間に合わせて書き換える（1秒ずつずれずに減らす）
        wait_ms = int((remaining - (left - 1)) * 1000) + 10
        self.root.after(max(50, min(1000, wait_ms)), self.tick_auto)

    def set_result(self, text: str, color: str) -> None:
        """結果の文を出す。空なら隠す（ボタン列のすぐ上、一覧より先に場所を取る）。"""
        if text and self.auto_prefix:
            text = self.auto_prefix + text
        self.result.configure(text=text, foreground=color)
        if text:
            if not self.result.winfo_manager():
                self.result.pack(side="bottom", fill="x", before=self.mid)
        else:
            self.result.pack_forget()

    def show_ops(self, show: bool) -> None:
        """候補が無いときは、押せないボタン（チェック・1件・復元）を隠す。"""
        for b in (self.all_btn, self.none_btn, self.single_btn, self.restore_btn):
            b.pack_forget()
        if show:
            self.all_btn.pack(side="left", before=self.reload_btn)
            self.none_btn.pack(side="left", padx=6, before=self.reload_btn)
            self.single_btn.pack(side="left", padx=(18, 0), after=self.reload_btn)
            self.restore_btn.pack(side="right", padx=8, after=self.close_btn)

    # ---- データ ----------------------------------------------------------

    def reload(self) -> None:
        if self.busy:
            return  # 起動の途中は作り直さない（結果を反映する行が消えるため）
        self.auto_prefix = ""
        # 付け外しした行と、直前の復元で開けなかった行（チェックを残すと言っている）は
        # チェックを引き継ぐ
        keep = {
            sid: row.checked
            for sid, row in self.rows.items()
            if sid in self.touched or row.failed
        }
        # 直前にチェックが付いていた行。再読み込みで外れたら、触っていない行でも
        # 知らせる（中核が最初から外した行も含む。15回目の評価）
        prev_checked = {
            sid for sid, row in self.rows.items() if row.checked and row.restorable
        }
        # 直前の復元で開けなかった行。「チェックを残す・もう一度押せば開き直す」と
        # 言っているので、同じ名前のもう1件をこの画面で開いていても外さない（16回目の評価）
        prev_failed = {sid for sid, row in self.rows.items() if row.failed}
        # 同じ名前が稼働中のため外れていて、自分では触っていない行。再読み込みで
        # 中核がチェックを付け直したら知らせる（黙って ☑ に変わらないように）
        prev_unchecked_same = {
            sid
            for sid, row in self.rows.items()
            if row.restorable
            and not row.checked
            and row.name_running
            and sid not in self.touched
        }
        sel = self.tree.selection()
        prev_excluded_all = set(self.excluded_sids)
        self.ov = ov = r.gather_candidates()
        self.rows = {}
        # 前の行を読んでいる途中ならやめる（行を作り直すので）
        self.stop_ended_read()
        # 会話ログの場所の表は読み込みごとに作り直す（新しい会話ログを拾うため。
        # 読んだ結果の控えは残り、変わっていない会話ログは読み直さない）
        self.cache.renew()
        for c in ov.candidates:
            sid = c.record["session_id"]
            # 会話ログは記録を見つけた置き場から読む（別口座の作業場は別口座の置き場）
            row = build_row(c, self.cache)
            if sid in keep and row.restorable:
                row.checked = keep[sid]  # 利用者が付け外ししたものは引き継ぐ
            self.rows[sid] = row
        if self.show_ended is None:
            # 前回分があれば過去分は畳んでおく（20件と数十件が1本に並ばないように）
            self.show_ended = not any(x.is_last for x in self.rows.values())
        # その場で末尾まで読むのは要る行だけ（過去分は開いたときに少しずつ読む）
        load_rows(
            rows_to_load_at_reload(
                self.rows,
                prev_checked
                | prev_failed
                | prev_unchecked_same
                | prev_excluded_all
                | set(sel),
            )
        )
        self.touched &= set(self.rows)
        self.ack_same &= set(self.rows)
        # 開けなかった行のチェックを残すのは、同じ名前のもう1件をこの画面で開いた
        # ときだけ（外で動き出したときは外して知らせる。17回目の評価）
        prev_opened = set(self.opened_names)
        prev_passed = set(self.passed_names)
        self.passed_names = set()
        self.opened_names = set()
        self.opened_sids = set()
        self.row_taken = {}
        # 除外した行は、同じ名前が動いている間は理由を引き継ぐ（18回目の評価）
        prev_excluded = self.excluded_sids & set(self.rows)
        self.excluded_sids = set(prev_excluded)
        # 同じ名前が稼働中か（中核の gather_candidates と同じく、直前に開かれた名前も
        # 数える）。判定はここでだけ行う
        self.running_at_load = set(ov.running_names) | r.recently_launched_names(
            time.time()
        )
        unchecked = []
        unchecked_own = []  # この画面で同じ名前のもう1件を開いたために外した行
        reopenable = []
        rechecked = []
        self.unchecked_at_reload = set()
        self.same_at_load = set()
        for sid, row in self.rows.items():
            row.name_running = r.name_running(row.rec, self.running_at_load)
            if row.name_running:
                self.same_at_load.add(sid)
            elif sid in prev_unchecked_same and row.checked:
                rechecked.append(r.tab_title(row.rec, row.info))
            if sid in prev_excluded and not row.name_running:
                # 除外した理由（同じ名前が稼働中）が無くなった。戻し忘れないよう知らせる
                self.excluded_sids.discard(sid)
                if row.restorable and not row.checked:
                    reopenable.append(r.tab_title(row.rec, row.info))
            if (
                row.name_running
                and sid in prev_failed
                and row.checked
                and r._name_in(r.resume_args(row.rec, None)) in prev_opened
            ):
                self.ack_same.add(sid)
            if not row.name_running:
                self.ack_same.discard(sid)
            elif (row.checked or sid in prev_checked) and sid not in self.ack_same:
                # 付けたあとで同じ名前が動き出した行（知らずに付いている）は外して知らせる。
                # 動き出したのがこの画面で開いたものなら、そう書き分ける（20回目の評価）
                row.checked = False
                self.unchecked_at_reload.add(sid)
                title = r.tab_title(row.rec, row.info)
                if r._name_in(r.resume_args(row.rec, None)) in prev_passed:
                    unchecked_own.append(title)
                else:
                    unchecked.append(title)
        notes = []
        if unchecked_own:
            notes.append(
                "、".join(f"『{t}』" for t in unchecked_own)
                + "は、同じ名前のもう1件をこの画面で開いたのでチェックを外しました"
                "（開くときは左端の ☐ を付け直してください）。"
            )
        if unchecked:
            notes.append(
                "、".join(f"『{t}』" for t in unchecked)
                + "は、同じ名前のセッションが動き出したためチェックを外しました"
                "（開くときは左端の ☐ を付け直してください）。"
            )
        if rechecked:
            notes.append(
                "、".join(f"『{t}』" for t in rechecked)
                + "は、同じ名前のセッションが止まったのでチェックを付けました"
                "（開かないときは左端の ☑ を外してください）。"
            )
        if reopenable:
            notes.append(
                "、".join(f"『{t}』" for t in reopenable)
                + "は、同じ名前のセッションが止まったので開けます"
                "（開くときは左端の ☐ を付けてください）。"
            )
        self.set_result("\n".join(notes), COLOR_NOTE)
        self.render_tree(sel[0] if sel else None)
        self.render_header()
        self.update_buttons()

    def names_in_use(self) -> set[str]:
        """名前の重なり（名前なしで開く）の判定に使う名前。この画面で開いたものも入れる。"""
        return self.running_at_load | self.opened_names

    def fresh_names(self) -> dict[str, set[str]] | None:
        """押した時点で使われている名前 → それを使っているセッション ID。

        動いているものと直前に開かれたものを取り直す。この画面で開いたセッションは
        ID で除く（同じ一括の残りや、開けなかった行を止めないため）。取り直せなければ
        None（確かめずに開かないよう、呼び出し側は止める）。
        """
        used: dict[str, set[str]] = {}
        try:
            for s in r.current_live(r.load_trial_conf()):
                if s.name and s.session_id not in self.opened_sids:
                    used.setdefault(s.name, set()).add(s.session_id)
            for sid, e in r._launched_entries(time.time()).items():
                name = e.get("name")
                if isinstance(name, str) and name and sid not in self.opened_sids:
                    used.setdefault(name, set()).add(sid)
        except Exception:
            r.log.exception("動いているセッションを取り直せませんでした")
            return None
        return used

    @staticmethod
    def same_now(row: Row, used: dict[str, set[str]]) -> bool:
        """押した時点で、この行の名前をほかのセッションが使っているか。

        行そのもののセッションは除く（外でその行自身が開かれただけのときに、
        「同じ名前が動き出した」と言わないため。16回目の評価）。
        """
        sid = row.rec["session_id"]
        names = {n for n, sids in used.items() if sids - {sid}}
        return r.name_running(row.rec, names)

    def fresh_same(self, rows: list[Row], used: dict[str, set[str]]) -> list[Row]:
        """押した時点で同じ名前が使われている行（知ったうえで付けた行は除く）。"""
        return [
            x
            for x in rows
            if self.same_now(x, used) and x.rec["session_id"] not in self.ack_same
        ]

    def retry_phrase(self, rows: list[Row], bulk: bool) -> str:
        """押し直しの案内（押した時点で決める）。

        エラーが返ってきた時点のボタンの文字を使うと、起動を待つ間に別の行を選んで
        いた場合に、押せないボタンや別の行のボタンを案内してしまう（25回目の評価）。
        """
        if not rows:
            return "もう一度押してください。"
        # ボタン名だけを1行に置く（Tk は行に普通の空白が無いと任意の文字で割るので、
        # 改行されない空白では割れを防げなかった。27回目の評価）
        if bulk:
            return (
                "もう一度、次のボタンを押してください：\n"
                f"「チェックした {len(rows)} 件を復元」"
            )
        row = rows[0]
        verb = (
            "この行だけ開く"
            if row.how == r.HOW_TERMINAL
            else "この行だけ画面を出さずに再開"
        )
        # ボタンの文字と完全にそろえる（同じ名前が稼働中なら注記も付く。26回目の評価）。
        # どの行かは名前で言わない（同じ名前の行が並ぶと分からない）。エラーのときは
        # 押した行を選び直す（finish_restore）
        note = f"（{ST_SAME}）" if row.name_running else ""
        return f"もう一度、次のボタンを押してください：\n「{verb}{note}」"

    def stop_unverified(self, retry: str) -> None:
        """動いているものを取り直せなかったときの案内（確かめずに開かない）。"""
        # 文ごとに改行し、ログの場所は1行に単独で置く（Tk は空白でしか折り返さず、
        # ボタン名や場所の途中で割れたため。26回目の評価）
        self.set_result(
            "いま動いているセッションを確かめられなかったため、開いていません。\n"
            f"少し待って、{retry}\n"
            f"続くときはログを見てください：\n{r.LOG_PATH}",
            COLOR_NG,
        )

    def render_tree(self, select: str | None = None) -> None:
        """区切りの行つきで一覧を作り直す。"""
        self.tree.delete(*self.tree.get_children())
        last = [x for x in self.rows.values() if x.is_last]
        ended = [x for x in self.rows.values() if not x.is_last]
        if last:
            self.tree.insert(
                "",
                "end",
                iid=SEP_LAST,
                values=(
                    "",
                    "前回の終了時に稼働",
                    "",
                    f"{len(last)} 件",
                    "",
                    # 列の幅で切れないよう短く。押したときの規則は、この行を選ぶと
                    # 詳細欄に出る
                    # 列の幅で切れないよう短く（長くすると末尾の ▣ の説明が切れた）。
                    # 押したときの規則は、この行を選ぶと詳細欄に出る
                    "← 左の印で一括付け外し（▣＝一部）",
                    "",
                ),
                tags=("sep",),
            )
            for row in last:
                self.insert_row(row)
        if ended:
            self.tree.insert(
                "", "end", iid=SEP_ENDED, values=self.ended_sep_values(), tags=("sep",)
            )
            if self.show_ended:
                for row in ended:
                    self.insert_row(row)
        self.render_body(select)
        self.update_group_marks()
        if ended and self.show_ended:
            # まだ読んでいない過去分を、画面を止めないよう少しずつ読む
            self.start_ended_read()

    # ---- 過去分の会話ログを少しずつ読む ---------------------------------------

    def start_ended_read(self) -> None:
        """開いている過去分のうち、まだ読んでいない行を after で少しずつ読み始める。"""
        if self.reader is not None and not self.reader.stopped:
            return  # 読んでいる途中（同じ読み込みの行）
        rows = [x for x in self.rows.values() if not x.is_last and not x.loaded]
        if not rows:
            return
        self.reader = EndedReader(rows)
        if self.sync:
            # 試験用: その場で全部読む
            self.reader.read_some(max_rows=len(rows), max_sec=float("inf"))
            self._apply_read()
            return
        self._read_after = self.root.after(1, self._read_step)
        self.update_group_marks()

    def _read_step(self) -> None:
        """after から呼ぶ: 上限（件数・秒）まで読み、読めた行を書き直す。"""
        self._read_after = None
        reader = self.reader
        if reader is None or reader.stopped:
            return
        more = reader.read_some()
        self._apply_read()
        if more and self.reader is reader:
            self._read_after = self.root.after(1, self._read_step)

    def _apply_read(self) -> None:
        reader = self.reader
        if reader is None:
            return
        did = False
        for row, result in reader.take():
            sid = row.rec["session_id"]
            if self.rows.get(sid) is row and row.apply(result):
                self.refresh_row(sid)
                did = True
        if did:
            # 読めた行の引数（権限モード）を決め直す（表示と起動を食い違わせない）
            self.update_plan()
        if reader.finished:
            self.reader = None
        self.update_group_marks()

    def stop_ended_read(self) -> None:
        """読んでいる途中ならやめる（閉じる・畳む・読み込み直す）。読めた分は残す。"""
        if self._read_after is not None:
            try:
                self.root.after_cancel(self._read_after)
            except tk.TclError:
                pass
            self._read_after = None
        if self.reader is not None:
            self.reader.stop()
            self.reader = None

    def ended_sep_values(self) -> tuple:
        """「以前に終了したもの」の区切りの行。畳んでいてもチェック中の件数を出す。"""
        ended = [x for x in self.rows.values() if not x.is_last]
        n_checked = sum(1 for x in ended if x.checked and x.restorable)
        # 件数は狭い状態の列ではなく、広がる「最後の依頼」の列に出す（切れて見えないため）
        if self.busy:
            # 起動中は畳む・開くが効かないので「クリックで…」を出さない（壊れて見えるため。
            # 28回目の評価）。「― 起動中」と書くと過去分まで起動中に読めたので、件数だけに
            # する。説明は詳細欄に書く（30・31回目の評価）
            action = ""
        else:
            action = "クリックで隠す" if self.show_ended else "クリックで表示"
        # 件数を先に置く（列が狭いと末尾から見切れ、チェックの件数が読めなかった。
        # 29回目の評価）。チェックの件数は「☑ N 件」と短く書き、既定の幅で案内まで
        # 読めるようにする（前回分の区切りの「☑」と同じ印。30回目の評価）
        hint = f"過去 {r.HISTORY_DAYS} 日・{len(ended)} 件"
        if n_checked:
            hint += f"（☑ {n_checked} 件）"
        if self.reader is not None:
            # 開いた過去分を少しずつ読んでいる間は、進み具合を出す
            hint += "・" + self.reader.progress_text()
        if action:
            hint += " ― " + action
        return (
            "▼" if self.show_ended else "▶",
            "以前に終了したもの",
            "",
            "",
            "",
            hint,
            "",
        )

    def update_group_marks(self) -> None:
        """区切りの行の印（前回分のチェックが全部／一部／無し）と件数を更新する。

        ☑ は全部付いているときだけ。一部なら ▣（同じ名前が稼働中のものを外した最初の
        状態が多い）。押すと、1件でも付いていれば全部外し、無ければ付ける。
        """
        if self.tree.exists(SEP_LAST):
            last = [x for x in self.rows.values() if x.is_last and x.restorable]
            n_on = sum(1 for x in last if x.checked)
            if not last:
                mark = CHECK_NA
            elif n_on == len(last):
                mark = CHECK_ON
            elif n_on:
                mark = CHECK_PART
            else:
                mark = CHECK_OFF
            # 件数は状態の列に（「最後の依頼」の列に足すと案内の末尾が切れるため）。
            # 分母は印と同じく開ける行だけ（開けない・開いた行を入れると、☑ なのに
            # 「4 件中 3 件」と一部に見えるため。10回目の評価）
            total = len([x for x in self.rows.values() if x.is_last])
            count = f"{len(last)} 件中 {n_on} 件 ☑" if last else f"{total} 件"
            vals = list(self.tree.item(SEP_LAST)["values"])
            vals[0], vals[3] = mark, count
            self.tree.item(SEP_LAST, values=vals)
        if self.tree.exists(SEP_ENDED):
            self.tree.item(SEP_ENDED, values=self.ended_sep_values())

    def insert_row(self, row: Row) -> None:
        sid = row.rec["session_id"]
        self.tree.insert(
            "", "end", iid=sid, values=self.values(row), tags=self.tags(row)
        )

    def update_headline(self) -> None:
        """見出し（前回分の件数と、チェックを外している理由）を書き直す。

        付け外しのたびに呼ぶ（再読み込みのときだけだと、チェックを付けたあとも
        「外しています」のまま残るため。10回目の評価）。
        """
        ov = self.ov
        if ov is None:
            return
        last = [x for x in self.rows.values() if x.is_last]
        bad = sum(1 for x in last if x.problem)
        if last:
            text = (
                f"前回の終了時（{r.fmt_time(ov.prev_end)} ごろ）に動いていた"
                f"セッション：{len(last)} 件"
            )
            same = sum(
                1 for x in last if x.name_running and x.restorable and not x.checked
            )
            notes = []
            if bad:
                notes.append(f"{bad} 件は復元できず")
            if same:
                notes.append(
                    f"{same} 件は同じ名前のものが稼働中のためチェックを外しています"
                )
            if notes:
                text += "（うち " + "、".join(notes) + "）"
        elif self.rows:
            text = "前回の終了時から戻すセッションはありません。最近閉じたものにチェックを付けて開けます。"
        else:
            text = "前回の終了時から戻すセッションはありません"
        self.header.configure(text=text)

    def render_header(self) -> None:
        ov = self.ov
        self.update_headline()
        if ov.state_error:
            self.status.configure(
                text=f"● 記録を読めません：{ov.state_error}", foreground=COLOR_NG
            )
            self.start_btn.pack_forget()
        elif ov.daemon_ok:
            self.status.configure(
                text=f"● 記録中：いま {len(ov.running_ids)} 件が実行中（最終確認 "
                f"{r.fmt_time(ov.last_tick)}）。このまま再起動しても、この画面から戻せます。",
                foreground=COLOR_OK,
            )
            self.start_btn.pack_forget()
        else:
            self.status.configure(
                text="● 記録が止まっています。このまま再起動すると、いま動いているセッションは復元できません。",
                foreground=COLOR_NG,
            )
            self.start_btn.pack(side="left", padx=8)
        # Tk のラベルは空白の位置でしか折り返さず、日本語は不自然な所で切れるので、
        # 行は自分で分けておく
        note = (
            "チェック（☑）したものを元の場所で開きます（左端のクリックかスペースで"
            "付け外し）。\n"
            "開く場所：画面（1）＝Windows Terminal のタブ／窓なし（1）・裏（0）＝"
            "画面を出さずに再開（claude.ai から操作）。数字は Windows のセッション番号です。"
            + (
                "\n「・連携」＝連携アプリ経由で再開（そこから /clear を送れます）。"
                if r.USE_COMPANION_RESUME and r.companion_enabled()
                else ""
            )
        )
        shown = [x for x in self.rows.values() if x.is_last or self.show_ended]
        if any(x.problem or x.failed for x in shown):
            # 赤い行があるときだけ説明する（縦の場所を取らないため）
            note += (
                "\n赤字は開けない・開けなかったもの。理由は状態の列と下の欄に出ます"
                "（開けなかったものは、もう一度「復元」を押すと開き直します）。"
            )
        if self.startup:
            note += "\nこの画面を閉じても、デスクトップの「Claudeセッション復元」からいつでも開けます。"
        self.subheader.configure(text=note if self.rows else "")

    def render_body(self, select: str | None) -> None:
        """候補の有無で、一覧＋詳細と「ありません」の表示を切り替える。"""
        self.show_ops(bool(self.rows))
        if self.rows:
            self.empty.pack_forget()
            self.sb.pack(side="right", fill="y")
            self.tree.pack(side="left", fill="both", expand=True)
            if not self.detail_shown:
                self.mid.add(self.detail_frame, weight=2)
                self.detail_shown = True
            shown = [i for i in self.tree.get_children() if i in self.rows]
            # 区切りの行（キー操作で止まっていた）も、残っていればそのまま選んでおく
            keep = select and self.tree.exists(select)
            target = select if keep else (shown[0] if shown else None)
            if target:
                self.tree.selection_set(target)
                self.tree.focus(target)
                self.tree.see(target)
            else:
                # 選べる行が無い（過去分だけで畳んだ等）。詳細欄とボタンを空の状態にそろえる
                self.tree.selection_set(())
                self.on_select()
            self.tree.focus_set()
        else:
            self.tree.pack_forget()
            self.sb.pack_forget()
            if self.detail_shown:
                self.mid.forget(self.detail_frame)
                self.detail_shown = False
            n = len(self.ov.running_ids)
            if self.ov.daemon_ok:
                text = f"いま {n} 件が実行中です。\n再起動後のログオン時に、ここから戻せます。"
            else:
                text = (
                    f"いま {n} 件が実行中です。\n上の「記録を始める」を押すと、"
                    "再起動後にここから戻せます。"
                )
            self.empty.configure(text=text)
            self.empty.pack(fill="both", expand=True)

    def values(self, row: Row):
        if row.done == ST_PENDING:
            mark = "…"  # 起きたかどうかまだ分からない（✓ にしない）
        elif row.done:
            mark = CHECK_DONE
        elif not row.restorable:
            mark = CHECK_NA
        else:
            mark = CHECK_ON if row.checked else CHECK_OFF
        return (
            mark,
            r.tab_title(row.rec, row.info),
            where_text(row.rec, row.args or None, row.opened_web),
            row.state_text(),
            *row_time_prompt(row),
            short_folder(row.rec.get("cwd", "")),
        )

    def tags(self, row: Row):
        if row.done == ST_PENDING:
            return ("ended",)  # 失敗ではないので赤くしない
        if row.done:
            return ("done",)
        if row.problem or row.failed:
            return ("bad",)
        return () if row.is_last else ("ended",)

    def refresh_row(self, sid: str) -> None:
        if self.tree.exists(sid):
            row = self.rows[sid]
            self.tree.item(sid, values=self.values(row), tags=self.tags(row))

    def checked_rows(self) -> list[Row]:
        return [x for x in self.rows.values() if x.checked and x.restorable]

    def selected_row(self) -> Row | None:
        sel = self.tree.selection()
        return self.rows.get(sel[0]) if sel else None

    # ---- 操作 ------------------------------------------------------------

    def toggle(self, sid: str) -> None:
        if self.busy:
            return  # 起動の途中は付け外しさせない（ボタンと同じ扱い）
        row = self.rows.get(sid)
        if not row or not row.restorable:
            return
        row.checked = not row.checked
        self.touched.add(sid)
        self.note_ack(row)
        self.refresh_row(sid)
        self.on_select()  # 詳細欄の「チェック済み／なし」も書き直す

    def toggle_ended(self) -> None:
        if self.busy:
            return  # 起動の途中は一覧を作り直さない（ほかの一覧の操作と同じ扱い）
        self.show_ended = not self.show_ended
        if self.show_ended:
            # 開くときは場所の表を作り直す（まだ読んでいない行が、読み込みの後に
            # 別のフォルダへ移った会話ログを拾うため。「会話ログがありません」の行は
            # 再読み込みまで変わらない）
            self.cache.renew()
        else:
            self.stop_ended_read()  # 畳んだら読むのをやめる（読めた分は残す）
        sel = self.tree.selection()
        self.render_tree(sel[0] if sel else None)
        self.render_header()  # 赤字の説明は見えている行で決めるので書き直す

    def on_click(self, event) -> str | None:
        if self.tree.identify_region(event.x, event.y) != "cell":
            return None
        sid = self.tree.identify_row(event.y)
        on_check = self.tree.identify_column(event.x) == "#1"
        if sid == SEP_ENDED:
            self.toggle_ended()
            return "break"
        if sid == SEP_LAST:
            if on_check:
                self.toggle_last()  # 区切りの行の ☑ で前回分をまとめて切り替える
            else:
                # ☑ 以外を押しても無反応だと壊れて見えるので、区切りの行を選んで詳細欄に
                # できることを案内する（キー操作で止まったときと同じ状態にそろえる。
                # 結果欄には出さない＝直前の復元の結果を消さない）
                self.tree.selection_set(SEP_LAST)
                self.tree.focus(SEP_LAST)
                self.on_select()
            return "break"
        if sid and on_check:
            self.toggle(sid)
        return None

    def on_double(self, event) -> str | None:
        # ダブルクリックは他のアプリでは「開く」なので、☑ を黙って外さないよう何もしない。
        # 左端の ☑ を素早く2回押したときだけ、2回目も切り替える（1回目は on_click 済み）。
        # 区切りの行は、1回目のクリックで開閉済みなので何もしない（2回目で閉じ戻さない）
        if self.tree.identify_region(event.x, event.y) != "cell":
            return None
        sid = self.tree.identify_row(event.y)
        on_check = self.tree.identify_column(event.x) == "#1"
        if sid == SEP_ENDED:
            return "break"
        if sid == SEP_LAST:
            if on_check:
                self.toggle_last()
            return "break"
        if sid in self.rows and on_check:
            self.toggle(sid)
        return None

    def on_return(self, event) -> str:
        """Enter: 区切りの行ではスペースと同じ（開閉・付け外し）。それ以外は復元。

        区切りの行で開くつもりの Enter が、チェック済みの前回分の復元になって
        画面が閉じてしまわないように（5回目の評価）。
        """
        if self.tree.focus() in (SEP_LAST, SEP_ENDED):
            return self.on_space(event)
        self.restore_checked()
        return "break"

    def on_space(self, event) -> str:
        sid = self.tree.focus()
        if sid == SEP_ENDED:
            self.toggle_ended()
        elif sid == SEP_LAST:
            self.toggle_last()
        elif sid:
            self.toggle(sid)
        return "break"

    def on_select(self, event=None) -> None:
        # キー操作では区切りの行にも止まれる（スペースで前回分の付け外し・過去分の開閉が
        # できるように）。止まったときは詳細欄にその操作を案内する
        sel = self.tree.selection()
        row = self.rows.get(sel[0]) if sel else None
        if row is not None and row.load():
            # 選んだ行をいま読んだ。一覧の「最後の会話」「最後の依頼」も書き直す
            self.refresh_row(sel[0])
        self.update_buttons()  # 先に引数（名前の有無）を決め直してから詳細を書く
        if sel and sel[0] in (SEP_LAST, SEP_ENDED):
            self.show_sep_hint(sel[0])
        else:
            self.show_detail(self.selected_row())

    def note_ack(self, row: Row) -> None:
        """同じ名前が稼働中の行に、知ったうえでチェックを付けたかを覚える。"""
        sid = row.rec["session_id"]
        # 利用者が付け外ししたので、「復元のときに外した」「読み込み直したときに外した」
        # という理由はもう当たらない
        self.excluded_sids.discard(sid)
        self.unchecked_at_reload.discard(sid)
        if row.checked and row.name_running:
            self.ack_same.add(sid)
        else:
            self.ack_same.discard(sid)

    def set_rows(self, rows: list[Row], value: bool) -> None:
        for row in rows:
            if not row.restorable:
                continue
            # 「すべて外す」などの意図は、値が変わらない行にも当てはまるので触ったことに
            # する（再読み込みで付き直らないように。21回目の評価）。理由の印を消すのは
            # 値が変わる行だけ（すでに外れている除外した行の印を残す。20回目の評価）
            # 「すべて外す」は、もともと外れていた行にも当てはまる（付けるときは、
            # すでに付いていた行まで触ったことにしない。22回目の評価）
            if row.checked != value or not value:
                self.touched.add(row.rec["session_id"])
            if row.checked != value:
                row.checked = value
                self.note_ack(row)
                self.refresh_row(row.rec["session_id"])
        self.on_select()  # 詳細欄の「チェック済み／なし」も書き直す

    def last_to_check(self) -> list[Row] | None:
        """前回分をまとめてチェックするときの対象。やめたときは None。

        同じ名前のものが動いている行は、二重に動かすおそれがあるので含めるかを確かめる。
        問いを取り消したら、ほかの問いと同じく自動の復元を 30 秒延ばす（期限の後に
        取り消した直後に自動で押すと、やめたい人の意図に反する）。
        """
        last = [x for x in self.rows.values() if x.is_last and x.restorable]
        same = [x for x in last if x.name_running and not x.checked]
        if not same:
            return last
        rest = [x for x in last if x not in same]
        picked = self._ask_last_to_check(last, same, rest)
        if picked is None:
            self.defer_auto()
        return picked

    def _ask_last_to_check(self, last, same, rest) -> list[Row] | None:
        """同じ名前のものを含めるかを問う。やめたときは None。"""
        if not rest:
            # 前回分がすべて同じ名前のもの。「それ以外」が無いので2択にする
            ok = self.confirm(
                "前回分はすべて、同じ名前のセッションがすでに動いています。\n"
                "同じ作業が二重に動くことがあります。それでもチェックを付けますか？",
                "同じ名前のものにもチェック",
            )
            return last if ok else None
        if all(x.checked for x in rest):
            # 同じ名前のもの以外はもう付いている。3択の既定（それ以外にチェック）を
            # 選んでも何も変わらず、押したのに効かないように見えるので2択にする
            ok = self.confirm(
                "同じ名前のもの以外は、すでにチェックしてあります。\n"
                f"残りの {len(same)} 件は、同じ名前のセッションがすでに動いています。"
                "それらにもチェックを付けますか？",
                "同じ名前のものにもチェック",
            )
            return last if ok else None
        # 標準の「はい／いいえ／キャンセル」は Enter で「はい」（危ないほう）になり、
        # 「いいえ」も操作になって紛らわしいので、ボタンの言葉を自分で決める
        ans = self.ask_choice(
            f"前回分のうち {len(same)} 件は、同じ名前のセッションがすでに動いています。\n"
            "それらにもチェックを付けると、同じ作業が二重に動くことがあります。",
            [
                "同じ名前のもの以外にチェック",
                "同じ名前のものも含めてチェック",
                "やめる",
            ],
            default=0,
        )
        if ans == 0:
            return rest
        if ans == 1:
            return last
        return None

    def ask_choice(
        self, text: str, choices: list[str], default: int, recommend: bool = True
    ) -> int | None:
        """ボタンの言葉を決められる確認の窓。押したボタンの番号（閉じたら None）。

        最初は default のボタンにフォーカスがある。Enter はフォーカスのあるボタン
        （Tab で移したらそのボタン）、Esc と × は None。
        recommend: 既定のボタンに「（おすすめ）」を付けるか（既定が取り消しのときは
        付けない。押した操作を勧めないように読めるため）。
        """
        win = tk.Toplevel(self.root)
        win.title(r.APP_TITLE)
        win.transient(self.root)
        win.resizable(False, False)
        box = {"ans": None}
        frame = ttk.Frame(win, padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=text, font=FONT, justify="left").pack(anchor="w")
        row = ttk.Frame(frame)
        row.pack(fill="x", pady=(14, 0))

        def pick(i):
            box["ans"] = i
            win.destroy()

        buttons = []
        for i, label in enumerate(choices):
            b = ttk.Button(
                row,
                text=label + ("（おすすめ）" if i == default and recommend else ""),
                style="Accent.TButton" if i == default else "TButton",
                command=lambda i=i: pick(i),
            )
            b.pack(side="left", padx=(0 if i == 0 else 8, 0))
            buttons.append(b)

        def on_enter(_e):
            # ttk のボタンは Enter に反応しないので、フォーカスのあるボタンを押す
            focused = win.focus_get()
            if focused in buttons:
                focused.invoke()
            else:
                pick(default)

        win.bind("<Return>", on_enter)
        win.bind("<Escape>", lambda e: win.destroy())
        win.protocol("WM_DELETE_WINDOW", win.destroy)
        # 主窓の中央に出す（画面の左上に出ると、視線が反対の隅へ飛ぶため）
        win.update_idletasks()
        x = (
            self.root.winfo_rootx()
            + (self.root.winfo_width() - win.winfo_reqwidth()) // 2
        )
        y = (
            self.root.winfo_rooty()
            + (self.root.winfo_height() - win.winfo_reqheight()) // 2
        )
        # 主モニタの左や上にある副モニタでは座標が負になるので、0 で切らない。
        # Tk は「-100」を右端からの距離と読むので、負でも「+-100」と書く
        win.geometry(f"+{x}+{y}")
        # 後ろの一覧にフォーカスが残ると、Enter が一覧の「復元」になってしまうので、
        # 窓ごとフォーカスを移してから既定のボタンに合わせる
        win.lift()
        win.focus_force()
        buttons[default].focus_set()
        win.grab_set()
        self.modal += 1
        try:
            self.root.wait_window(win)
        finally:
            self.modal -= 1
        return box["ans"]

    def confirm(self, text: str, ok_label: str, cancel_label: str = "やめる") -> bool:
        """2択の確認（既定は取り消し）。

        標準の「はい／いいえ」は Esc でも × でも閉じず、言葉もほかの確認と違うので、
        ask_choice にそろえる（11回目の評価）。
        """
        # 「やめる」は3択と同じく右端に置き、既定（フォーカスと太字）にする
        return self.ask_choice(text, [ok_label, cancel_label], 1, recommend=False) == 0

    def select_last(self) -> None:
        if self.busy:
            return
        rows = self.last_to_check()
        if rows is not None:
            self.set_rows(rows, True)

    def select_none(self) -> None:
        if self.busy:
            return
        self.set_rows(list(self.rows.values()), False)

    def toggle_last(self) -> None:
        """区切りの行の印: 1件でも付いていれば全部外し、無ければ付ける。"""
        if self.busy:
            return
        last = [x for x in self.rows.values() if x.is_last and x.restorable]
        if any(x.checked for x in last):
            self.set_rows(last, False)
            return
        rows = self.last_to_check()
        if rows is not None:
            self.set_rows(rows, True)

    def update_plan(self) -> None:
        """各行で実際に渡す引数と「名前なしで開く」を、実際の起動と同じ判定で決め直す。

        チェックした行は、復元のときと同じ順番で名前の重なりを見る（同じ一括で同じ名前が
        2件あれば2件目が名前なしになる）。チェックしていない行は、それだけで開く場合で見る。
        """
        taken = self.names_in_use()

        def for_row(base: set[str], row: Row) -> set[str]:
            # この行の名前を使用中に数えるかは、この行の判定（同じ名前が稼働中・この画面で
            # 同じ名前を開いた）にそろえる。判定と詳細欄の文と「実行するコマンド」が
            # 食い違わないように（20回目の評価）
            name = r._name_in(r.resume_args(row.rec, None))
            if not name:
                return base
            if row.name_running or name in self.opened_names:
                return base | {name}
            return base - {name}

        # 一括の行は、復元のときと同じ順番で名前の重なりを見る（plan_args と同じ手順に、
        # 行ごとの補正を入れたもの。同じ一括で先に渡した名前は補正で消さない）
        checked = self.checked_rows()
        for x in checked:
            # 開くものは権限モードを引き継ぐので、まだ読んでいなければここで読む（保険）
            if x.load():
                self.refresh_row(x.rec["session_id"])
        planned: dict[str, list[str]] = {}
        given: set[str] = set()
        for x in checked:
            a = r.resume_args(x.rec, x.info, for_row(taken, x) | given)
            planned[x.rec["session_id"]] = a
            if r._name_in(a):
                given.add(r._name_in(a))
        for sid, row in self.rows.items():
            # 押した行は、押した時点で動いている名前＋この画面で開いた名前で決める
            own = (
                self.row_taken[sid] | self.opened_names
                if sid in self.row_taken
                else taken
            )
            single = r.resume_args(row.rec, row.info, for_row(own, row))
            # 「この行だけ開く」を押した行は、1件で開くときの引数を出す（押した時点の名前）
            args = single if sid in self.row_taken else (planned.get(sid) or single)
            would = r._name_in(r.resume_args(row.rec, row.info))
            drops = bool(would) and not r._name_in(args)
            row.args = args
            # 1件だけ開くときに名前の扱いが一括と変わるか（詳細欄で知らせる）
            row.single_differs = r._name_in(single) != r._name_in(args)
            if drops != row.drops_name:
                row.drops_name = drops
                self.refresh_row(sid)

    def update_buttons(self) -> None:
        self.update_plan()
        if self.auto_on:
            self.auto_text(max(0, self.auto_left()))
        n = len(self.checked_rows())
        self.restore_btn.configure(
            text=f"チェックした {n} 件を復元" if n else "復元",
            state="normal" if n else "disabled",
        )
        row = self.selected_row()
        name = ""
        if row:
            name = r.tab_title(row.rec, row.info)
            if len(name) > 14:
                name = name[:13] + "…"
        if self.busy:
            # 起動の途中は、復元ボタンも1件ボタンも押させない（二重に押さないように）
            self.restore_btn.configure(state="disabled")
            self.single_btn.configure(state="disabled")
        elif row and row.restorable:
            # 何をするか（動詞）を先頭に置く。狭いと末尾から削られるため、名前は省く
            # （名前は詳細欄の題「選択中の行：名前」に出ている。12回目の評価）
            verb = (
                "この行だけ開く"
                if row.how == r.HOW_TERMINAL
                else "この行だけ画面を出さずに再開"
            )
            note = f"（{ST_SAME}）" if row.name_running else ""
            self.single_btn.configure(text=f"{verb}{note}", state="normal")
        elif row and row.done == ST_PENDING:
            self.single_btn.configure(
                text=f"「{name}」は起動を確認中です", state="disabled"
            )
        elif row and row.done:
            self.single_btn.configure(text=f"「{name}」は実行中です", state="disabled")
        elif row:
            self.single_btn.configure(text=f"「{name}」は開けません", state="disabled")
        else:
            self.single_btn.configure(
                text="行を選ぶと1件だけ開けます", state="disabled"
            )
        has_last = any(x.is_last and x.restorable for x in self.rows.values())
        self.all_btn.configure(state="normal" if has_last else "disabled")
        self.none_btn.configure(state="normal" if n else "disabled")
        if self.busy:
            # 起動の途中は一覧を作り直す操作もさせない（結果を反映する行が消えるため）
            for b in (self.all_btn, self.none_btn, self.reload_btn, self.start_btn):
                b.configure(state="disabled")
        else:
            for b in (self.reload_btn, self.start_btn):
                b.configure(state="normal")
        self.update_group_marks()
        self.update_headline()

    def restore_checked(self, auto: bool = False) -> None:
        """チェックした行を開く。

        auto: 放置による自動の復元。誰も見ていないので確認の窓は出さず、迷うものは
        安全側（同じ名前が動き出したものは開かない・件数が多くても開く）で決める。
        """
        if self.busy:
            return  # 起動の途中は Enter でも始めない（ボタンと同じ扱い）
        rows = self.checked_rows()
        if not rows:
            return
        # 再読み込みのあとで同じ名前が動き出した行があれば尋ねる（黙って外したり
        # 開いたりしない）。知ったうえで付けた行は重ねて確かめない
        if not auto:
            # 自分で押した。前の自動の復元の印は外す
            self.auto_prefix = ""
        names = self.fresh_names()
        if names is None:
            if auto and self.auto_tries < AUTO_RETRY_MAX:
                # 誰も見ていないときの一時的な失敗で、自動の復元を丸ごと抜かさない。
                # 少し待ってからもう一度押す（回数に上限。10/10 の評価）
                self.auto_tries += 1
                # まだ人が見ていないので、帯と一緒に手前の固定も戻す
                self.root.attributes("-topmost", True)
                self.start_auto(AUTO_RETRY_SEC)
                return
            if auto:
                self.auto_prefix = (
                    f"時間が来たので自動で復元しようとしましたが、{self.auto_tries + 1} 回"
                    f"試して開けませんでした（{time.strftime('%H:%M')}）。\n"
                )
            self.stop_unverified(self.retry_phrase(rows, True))
            return
        if auto:
            self.auto_prefix = (
                f"時間が来たので、自動で「チェックした {len(rows)} 件を復元」を押しました"
                f"（{time.strftime('%H:%M')}）。\n"
            )
        same = self.fresh_same(rows, names)
        excluded_rows: list[Row] = []
        if same and auto:
            # 誰も見ていないので尋ねず、同じ名前が動き出したものは開かない（二重にしない）
            excluded_rows = same
            rows = [x for x in rows if x not in same]
        elif same:
            shown = "、".join(r.tab_title(x.rec, x.info) for x in same[:5]) + (
                " ほか" if len(same) > 5 else ""
            )
            note = (
                "同じ作業が二重に動くことがあります（開くときは、あなたが付けた名前"
                "（-n）は付けずに開きます）。"
            )
            if len(same) == len(rows):
                # 「以外を開く」は0件になるので、2択にする（既定を選んで何も起きない、
                # を防ぐ。15回目の評価）。ほかに開くものが無いので「も含めて」と言わない
                if len(rows) == 1:
                    text = (
                        f"『{same[0].rec.get('name')}』という名前のセッションが、この一覧を"
                        "読み込んだあとで動き出しました。\n" + note
                    )
                    ok_label = "名前を付けずに開く"
                else:
                    text = (
                        f"チェックした {len(rows)} 件とも、この一覧を読み込んだあとで"
                        f"同じ名前のセッションが動き出しました（{shown}）。\n" + note
                    )
                    ok_label = f"{len(rows)} 件とも開く（名前は付けずに）"
                if not self.confirm(text, ok_label):
                    self.defer_auto()
                    return
            else:
                rest = len(rows) - len(same)
                ans = self.ask_choice(
                    f"チェックしたうち {len(same)} 件は、この一覧を読み込んだあとで"
                    f"同じ名前のセッションが動き出しました（{shown}）。\n" + note,
                    [
                        f"同じ名前のもの以外の {rest} 件を開く",
                        "同じ名前のものも含めて開く",
                        "やめる",
                    ],
                    default=0,
                )
                if ans is None or ans == 2:
                    self.defer_auto()
                    return
                if ans == 0:
                    excluded_rows = same
                    rows = [x for x in rows if x not in same]
        # 件数の確認は、同じ名前の確認で絞ったあとの件数で出す
        if (
            not auto
            and len(rows) > CONFIRM_OVER
            and not self.confirm(
                f"{len(rows)} 件を一度に開きます。PC が重くなることがあります。",
                f"{len(rows)} 件を開く",
            )
        ):
            self.defer_auto()
            return  # 「やめる」なら何も変えない（除外もまだ反映していない）
        # 開かなかった行は、選んだとおりチェックを外し、状態の列にも理由を出す
        # （チェック済みの普通の行に見えないように。16回目の評価）。付け外しした行として
        # 覚え、再読み込みで黙って付き直らないようにする（17回目の評価）
        excluded = [r.tab_title(x.rec, x.info) for x in excluded_rows]
        for x in excluded_rows:
            sid = x.rec["session_id"]
            x.checked = False
            x.name_running = True
            self.touched.add(sid)
            self.excluded_sids.add(sid)
            self.refresh_row(sid)
        if not rows:
            # 自動の復元で、チェックしたものがすべて同じ名前で開かなかった。行はほかの
            # 除外と同じくチェックを外して理由を出し、文もそろえる（10/10 の評価）。
            # 詳細欄も書き直す（「チェック済み」のまま残っていた。10/10 の再評価）
            self.on_select()
            self.set_result(
                f"同じ名前のセッションがすでに動いていたため、{len(excluded)} 件（"
                + "、".join(excluded[:5])
                + (" ほか" if len(excluded) > 5 else "")
                + "）は開かず、チェックを外しました（開くときは左端の ☐ を付け直して"
                "ください）。",
                COLOR_NOTE,
            )
            return
        # 自分で押して起動を始めたら、自動の復元は役目を終える（二重に押さない）
        self.cancel_auto(quiet=True)
        self.do_restore(rows, close_when_done=True, excluded=excluded)

    def restore_selected(self) -> None:
        row = self.selected_row()
        if not row or not row.restorable:
            return
        self.auto_prefix = ""
        # 押した時点の状態で確かめる（再読み込みの時点の判定は古いことがある。
        # 止まっていれば名前を付けて開くので、確認は出さない。15回目の評価）
        names = self.fresh_names()
        if names is None:
            self.stop_unverified(self.retry_phrase([row], False))
            return
        now_same = self.same_now(row, names)
        # この行の引数（名前を付けるか）は押した時点の名前で決める（実際の起動と同じ。
        # 止まっていれば名前を付けて開く）。一覧全体の判定には書き戻さない
        sid = row.rec["session_id"]
        self.row_taken[sid] = {n for n, sids in names.items() if sids - {sid}}
        if row.name_running != now_same:
            row.name_running = now_same
            self.refresh_row(row.rec["session_id"])
        # ボタン・詳細欄・見出し・引数をまとめて書き直す（確認の窓で「やめる」を選んでも
        # 古い表示が残らないように）
        self.on_select()
        if now_same and not self.confirm(
            f"『{row.rec.get('name')}』という名前のセッションがすでに動いています。\n"
            "同じ作業が二重に動くことがあります。\n"
            "（開くときは、あなたが付けた名前（-n）は付けずに開きます）",
            "名前を付けずに開く",
        ):
            # やめたら押した時点の判定は捨てる（残すと、あとで一括に入れたときの
            # 表示が一括の順番と食い違う。19回目の評価）
            self.row_taken.pop(sid, None)
            self.on_select()
            self.defer_auto()
            return
        self.do_restore([row], close_when_done=False)

    def do_restore(
        self, rows: list[Row], close_when_done: bool, excluded: list[str] = ()
    ) -> None:
        """復元を始める。起動は別のスレッドで行い、画面は固めない。

        画面を出さずに起こすもの（裏・非表示）はタスクスケジューラ経由で最大1分ほど
        待つことがある。その間に「応答なし」になると、×で閉じられたり二重に押されたり
        するため（6回目の評価）。
        """
        if self.busy:
            return
        # 開くものは会話ログ（権限モード・題名）を読んでから渡す（保険。ふつうは読み済み）
        load_rows(rows)
        # 押し直しの案内は押した時点で決める（起動中に選択が変わっても取り違えない）
        retry = self.retry_phrase(rows, close_when_done)
        self.busy = True
        # 開いたターミナルの窓がこの画面の裏に隠れないよう、手前の固定を外す
        self.release_topmost()
        self.root.configure(cursor="watch")
        hidden = any(x.how != r.HOW_TERMINAL for x in rows)
        web = any(via_companion(x.rec, x.args or None) for x in rows)
        self.set_result(
            "開いています…"
            + (
                # 連携アプリは1件ごとに claude の登録まで待つので、件数が多いと数分かかる
                "（連携アプリに再開を頼んでいます。まだ起きていなければ"
                "起きるまで待つため、数分かかることがあります。この画面を閉じても、"
                "起動は最後まで続きます）"
                if web
                else (
                    "（画面を出さずに再開するものがあるため、最大 1 分ほどかかります。"
                    "この画面を閉じても、起動は最後まで続きます）"
                    if hidden
                    else ""
                )
            ),
            COLOR_SUB,
        )
        # ボタンだけでなく詳細欄も書き直す（区切りの行に止まっていると、行の案内は
        # 「起動中は…」なのに詳細欄が「切り替えられます」のままだった。30回目の評価）
        self.on_select()
        items = [(x.rec, x.info) for x in rows]
        box: dict = {}

        def work():
            try:
                box["res"] = r.launch(items)
            except Exception as e:  # 想定外でも画面は落とさず、ログの場所を示す
                r.log.exception("復元に失敗")
                box["err"] = e

        if self.sync:
            work()
            self.finish_restore(rows, close_when_done, box, excluded, retry)
            return
        # daemon にしない: 起動の途中で画面を閉じても、プロセスは起動のスレッドが
        # 終わるまで待つ（後片付け・「直前に開いた」の記録・台帳への取り込みを
        # 途中で殺さないため。7回目の評価）
        try:
            threading.Thread(target=work, daemon=False).start()
        except RuntimeError as e:
            # スレッドを作れなかった。起動中のまま戻れなくならないよう、失敗として返す
            r.log.exception("起動のスレッドを作れませんでした")
            box["err"] = RuntimeError("PC の資源が足りません。")
            box["hint"] = f"ほかのアプリを閉じてから、{retry}"
            box["friendly"] = True
            self.finish_restore(rows, close_when_done, box, excluded, retry)
            return

        def poll():
            if "res" in box or "err" in box:
                self.finish_restore(rows, close_when_done, box, excluded, retry)
            else:
                self.root.after(200, poll)

        self.root.after(200, poll)

    def finish_restore(
        self,
        rows: list[Row],
        close_when_done: bool,
        box: dict,
        excluded: list[str] = (),
        retry: str | None = None,
    ) -> None:
        """起動が終わったら、結果を画面へ反映する（Tk のスレッドで呼ぶこと）。

        retry: 押し直しの案内（do_restore が押した時点で決めたもの）。
        """
        self.busy = False
        self.root.configure(cursor="")
        # 押した時点の判定は、起動が終われば使わない（開けずに残った行の表示が
        # 古い名前のままにならないように。19回目の評価）
        for x in rows:
            self.row_taken.pop(x.rec["session_id"], None)
        if "err" in box:
            # 自分で書いた案内はそのまま出す。想定外の例外の英語の文は結果欄に残さず、
            # 窓とログにだけ出す（21回目の評価）
            # 押し直しの案内は押した時点で決めたもの（24・25回目の評価）
            if retry is None:
                retry = self.retry_phrase(rows, close_when_done)
            # 1件のときは押した行を選び直して見える位置へ（起動を待つ間に別の行を
            # 選んでいても、案内のボタンを押せばその行が開くように。26回目の評価）
            reselected = False
            if not close_when_done and len(rows) == 1:
                sid1 = rows[0].rec["session_id"]
                # 選び直したかは作り直す前の選択で決める（render_tree が先にその行を
                # 選ぶので、あとから比べると選び直しの文が出なかった。28回目の評価）
                before = self.tree.selection()
                if (
                    not self.tree.exists(sid1)
                    and sid1 in self.rows
                    and not self.rows[sid1].is_last
                ):
                    # 過去分が畳まれていて一覧に無い。開いてから選び直す（選び直せないと、
                    # 案内どおりに押したとき別の行が開くため。27回目の評価）
                    self.show_ended = True
                    self.render_tree(sid1)
                    self.render_header()
                if self.tree.exists(sid1):
                    if self.tree.selection() != (sid1,):
                        self.tree.selection_set(sid1)
                        self.tree.focus(sid1)
                    self.tree.see(sid1)
                    reselected = before != (sid1,)
            # 選び直したならそう書く（黙って選択を変えない）。理由の次、押し直しの前に置く
            # （コロンの直後だと失敗の理由に読めるため。29回目の評価）
            moved = reselected and "選択を、開こうとした行に戻しました。\n" or ""
            friendly_text = "\n".join(
                x
                for x in (str(box["err"]), moved.rstrip("\n"), box.get("hint", ""))
                if x
            )
            reason = (
                friendly_text
                if box.get("friendly")
                else "想定外のエラーです。\n" + moved + f"少し待って、{retry}\n"
                "同じエラーが続くときは「再読み込み」を押してから試し、"
                f"それでも続くときはログを見てください：\n{r.LOG_PATH}"
            )
            self.set_result(
                f"開けませんでした：{reason}"
                + (
                    f"\n同じ名前のため開かなかった {len(excluded)} 件（"
                    + "、".join(excluded[:5])
                    + (" ほか" if len(excluded) > 5 else "")
                    + "）はチェックを外しました（開くときは左端の ☐ を付け直してください）。"
                    if excluded
                    else ""
                ),
                COLOR_NG,
            )
            # 詳細欄も書き直す（起動中の「切り替えられません」が残らないように。30回目の評価）
            self.on_select()
            if self.hidden_busy:
                self.root.deiconify()
                # lift だけだと前面ロックでほかの窓の裏に出ることがあるので、少しだけ手前に
                bring_to_front(self.root, False)
                self.hidden_busy = False
            self.show_error(
                (
                    # 窓も結果欄と同じ文にする（29回目の評価）
                    f"開けませんでした：{friendly_text}"
                    if box.get("friendly")
                    else "開けませんでした：想定外のエラーです。\n"
                    + moved
                    + f"少し待って、{retry}\n"
                    "同じエラーが続くときは「再読み込み」を押してから試し、それでも"
                    "続くときは下に書いた場所のログを見てください。"
                    "\n\n（エラーの内容："
                    # 中身の無い例外では型名だけにする（「RuntimeError: 」で切れて見えない
                    # ように。23回目の評価）
                    + (
                        f"{type(box['err']).__name__}: {box['err']}"
                        if str(box["err"])
                        else type(box["err"]).__name__
                    )
                    + "）"
                    # 本文で「下のログを見てください」と言うので、ここは場所だけ（同じ指示を
                    # 2回読ませない。24回目の評価）。自分で書いた案内は押し直しで完結する
                    # ので、ログの場所は想定外のエラーのときだけ付ける（30回目の評価）
                    + f"\n\nログの場所：\n{r.LOG_PATH}"
                ),
            )
            return
        res = box["res"]
        for row in rows:
            row.failed = ""
        for sid, why in res.failures.items():
            row = self.rows.get(sid)
            if row:
                row.failed = why  # チェックは残す（もう一度押せば開き直せる）
                self.refresh_row(sid)
        # 赤い行の有無で説明文が変わるので、見出しまわりを書き直す
        self.render_header()
        # 開いたもの・すでに動いていたもの・起動を確認中のものは、その場で選べなくする
        # （二重に開かないため）。行が見つからなくても落ちないようにする
        # 開いた・確認中のものの名前は「この画面で開いた名前」に入れる（同じ名前の
        # 残りの行は、名前なしで開く予定になる）
        self.opened_sids |= set(res.launched) | set(res.pending)
        for sid in res.launched + res.pending:
            row = self.rows.get(sid)
            if row:
                row.opened_web = sid in res.web_ids
        for sid in res.launched + res.pending:
            row = self.rows.get(sid)
            if row:
                # 実際に渡した名前（起動の処理が決めたもの）。無ければ画面の予測
                passed = res.names.get(sid, r._name_in(row.args))
                would = passed or r._name_in(r.resume_args(row.rec, row.info))
                if would:
                    self.opened_names.add(would)
                if passed:
                    self.passed_names.add(passed)
        for ids, state in (
            (res.launched, ST_DONE),
            (res.skipped, ST_BUSY),
            (res.pending, ST_PENDING),
        ):
            for sid in ids:
                row = self.rows.get(sid)
                if row:
                    row.done, row.checked = state, False
                    self.refresh_row(sid)
        failed = len(rows) - len(res.launched) - len(res.skipped) - len(res.pending)
        all_opened = len(res.launched) == len(rows)
        if all_opened and not res.hidden and res.web_fallback:
            # 連携アプリに頼むはずが従来へ戻した（その分は /clear を送れない）。画面は自動で
            # 閉じないので、閉じ方の案内を付け、注意の色にする（10/12 の評価）
            msg = res.message + "\n確認したら「閉じる」を押してください。"
            color = COLOR_NOTE
        elif all_opened and not res.hidden:
            msg, color = res.message, COLOR_OK
        elif all_opened:
            # 画面を出さずに再開したものがある。画面には何も現れないので、閉じずに案内を残す
            msg = res.message + "\n確認したら「閉じる」を押してください。"
            color = COLOR_OK
        elif failed and (res.launched or res.skipped or res.pending):
            # 一部だけ開けなかった。開けたものもあるので、全体を赤にはしない
            msg, color = res.message, COLOR_NOTE
        elif failed:
            msg, color = res.message, COLOR_NG
        else:
            # すでに動いていた・起動を確認中のものがあっただけ。失敗ではないので赤くしない
            msg = res.message
            if res.skipped:
                msg += "\nすでに動いているものはそのままで問題ありません。"
            msg += "\n確認したら「閉じる」を押してください。"
            color = COLOR_SUB
        if excluded:
            # 3択で「以外を開く」を選んだ。開かなかった行を伝え、窓は閉じない。
            # 「閉じる」の案内は最後に置き、色は注意（成功の緑にしない）
            body = msg.replace("\n確認したら「閉じる」を押してください。", "")
            msg = (
                body
                + f"\n同じ名前のため開かなかった {len(excluded)} 件（"
                + "、".join(excluded[:5])
                + (" ほか" if len(excluded) > 5 else "")
                + "）はチェックを外しました（開くときは左端の ☐ を付け直してください）。"
                + "\n確認したら「閉じる」を押してください。"
            )
            if color in (COLOR_OK, COLOR_SUB):
                color = COLOR_NOTE
        self.set_result(msg, color)
        # 区切りの行が選ばれていても正しく表示されるよう、選択の処理を通す
        self.on_select()
        if self.hidden_busy:
            # 起動中に閉じられていた。知らせることが無ければそのまま終わる
            if not failed and not res.pending and not excluded and not res.web_fallback:
                self.stop_ended_read()
                self.root.destroy()
                return
            self.root.deiconify()
            bring_to_front(self.root, False)
            self.hidden_busy = False
        if failed:
            reasons = "\n".join(res.errors) or res.message
            self.show_error(
                f"{failed} 件を開けませんでした。\n{reasons}\n\n"
                f"詳しくはログを見てください：\n{r.LOG_PATH}"
            )
        elif (
            close_when_done
            and all_opened
            and not res.hidden
            and not excluded
            and not res.web_fallback
        ):
            # 全件を Windows Terminal で開けたときだけ、結果が見えるよう少し待ってから閉じる。
            # 画面を出さずに再開したものがあるときは閉じない（画面に何も現れないので、
            # どこで操作するかの案内を読めるように残す）
            self.root.after(1200, self.root.destroy)

    def start_daemon(self) -> None:
        try:
            subprocess.Popen(
                [r.pythonw_exe(), os.path.join(r.HERE, "resumer.py"), "daemon"],
                close_fds=True,
            )
        except OSError as e:
            self.status.configure(
                text=f"● 記録を始められませんでした：{e}", foreground=COLOR_NG
            )
            return
        self.status.configure(text="● 記録を始めています…", foreground=COLOR_SUB)
        self.root.after(5000, self.check_daemon_started)

    def check_daemon_started(self) -> None:
        if self.busy or self.modal:
            # 起動の途中は一覧を作り直せないので、終わってから確かめる
            self.root.after(1000, self.check_daemon_started)
            return
        self.reload()
        if not self.ov.daemon_ok:
            self.status.configure(
                text=f"● 記録を始められませんでした（ログ: {r.LOG_PATH}）",
                foreground=COLOR_NG,
            )

    def show_error(self, text: str) -> None:
        """エラーの窓。出している間は確認の窓と同じく数え、自動の復元を押さない
        （窓の裏で起動が走らないように。10/10 の評価）。"""
        self.modal += 1
        try:
            messagebox.showerror(r.APP_TITLE, text, parent=self.root)
        finally:
            self.modal -= 1
            self.defer_auto()

    def close(self) -> None:
        # 「閉じる」を押したら自動の復元は止める。起動の途中に閉じて、失敗で窓が出し
        # 直された場合も、自動では押さない（10/10 の評価）
        self.cancel_auto(quiet=True)
        # 過去分を読んでいる途中でも、読むのをやめて閉じる
        self.stop_ended_read()
        if self.busy:
            # 起動の途中で閉じられた。結果を受け取るまで窓を隠して待ち、失敗や確認中が
            # あれば窓を出し直して知らせる。そのあいだに復元画面をもう一度開けるよう、
            # 多重起動防止は先に外す（8回目の評価）
            self.hidden_busy = True
            self.root.withdraw()
            if self.lock is not None:
                r.release_instance(self.lock)
                self.lock = None
            return
        self.root.destroy()

    # ---- 詳細表示 --------------------------------------------------------

    def show_detail(self, row: Row | None) -> None:
        t = self.detail
        t.configure(state="normal")
        t.delete("1.0", "end")
        self.detail_frame.configure(text="選択中の行")
        if row is not None:
            info = row.info
            # 実際に渡す引数（update_plan が起動と同じ判定で決めたもの）
            args = row.args or r.resume_args(row.rec, info, self.names_in_use())
            name = r.tab_title(row.rec, info)
            self.detail_frame.configure(text=f"選択中の行：{name}")
            if row.problem:
                t.insert("end", f"復元できません：{row.problem}\n\n", ("key", "warn"))
            elif row.failed:
                t.insert(
                    "end",
                    f"直前の復元で開けませんでした：{row.failed}\n"
                    "（チェックは残してあります。もう一度押すと開き直します）\n\n",
                    ("key", "warn"),
                )
            # 1行目に要約（場所・権限・フォルダ）。名前は題に出しているので重ねない
            t.insert(
                "end",
                f"{where_long(row.rec, args, row.opened_web)} ― {permission_text(args)} ― "
                f"{row.rec.get('cwd', '')}\n",
                "key",
            )
            # 「選択中の行」と「チェック」は別もの。この行が復元の対象かをはっきり書く
            if row.done == ST_PENDING:
                t.insert(
                    "end",
                    f"… {ST_PENDING}（時間内に起動を確認できませんでした。遅れて起動している"
                    "ことがあるので、2分ほど待ってから「再読み込み」で確かめてください）\n\n",
                )
            elif row.done:
                t.insert("end", f"✓ {row.done}\n\n")
            elif not row.restorable:
                t.insert("end", "－ 開けません\n\n")
            elif row.checked:
                n = len(self.checked_rows())
                t.insert(
                    "end",
                    f"☑ チェック済み（右下の「チェックした {n} 件を復元」で開きます）\n\n",
                )
            else:
                t.insert(
                    "end",
                    "☐ チェックなし（このままでは復元されません。"
                    "左下のボタンで1件だけ開けます）\n\n",
                )
            # 失敗ではないので赤くしない（赤はこの画面では「開けない」の色）
            if row.name_running and row.restorable:
                t.insert(
                    "end",
                    f"『{row.rec.get('name')}』という名前のセッションがすでに動いています。"
                    "同じ作業を二重に動かしていないか確かめてください"
                    + (
                        "（知ったうえでチェックを付けています）。"
                        if row.rec["session_id"] in self.ack_same
                        else (
                            "（復元のときに、開かずにチェックを外しました）。"
                            if row.rec["session_id"] in self.excluded_sids
                            else (
                                "（この一覧を読み込んだあとで動き出しました。"
                                "復元を押すと、開くかどうか確かめます）。"
                                if row.checked
                                else (
                                    "（一覧を読み込み直したときに、チェックを外しました）。"
                                    if row.rec["session_id"] in self.unchecked_at_reload
                                    else (
                                        "（そのため最初はチェックを外してあります）。"
                                        if row.rec["session_id"] not in self.touched
                                        and row.rec["session_id"] in self.same_at_load
                                        and row.is_last
                                        else "（チェックは付いていません）。"
                                    )
                                )
                            )
                        )
                    )
                    + "開く場合は、同じ名前のセッションが2つ並んで見分けが"
                    "つかなくならないよう、あなたが付けた名前（-n）は付けずに開きます。\n\n",
                    "note",
                )
            elif row.drops_name and row.restorable:
                own_name = r._name_in(r.resume_args(row.rec, None))
                cause = (
                    f"この画面で同じ名前『{own_name}』のセッションを先に開いた"
                    if own_name in self.passed_names
                    else (
                        f"同じ名前『{own_name}』のセッションが使われている"
                        if own_name in self.opened_names
                        else f"同じ一括で先に開くものと『{row.rec.get('name')}』という"
                        "名前が重なる"
                    )
                )
                t.insert(
                    "end",
                    cause
                    + "ため、この行には、あなたが付けた名前（-n）は付けずに開きます（同じ名前の"
                    "セッションが2つ並んで見分けがつかなくならないように）。"
                    + (
                        "左下のボタンで1件だけ開く場合は、名前を付けて開きます。"
                        if row.single_differs
                        else ""
                    )
                    + "\n\n",
                    "note",
                )
            if row.how != r.HOW_TERMINAL and row.restorable:
                t.insert(
                    "end",
                    "画面には何も出ません。再開したあとは claude.ai のセッション一覧から"
                    "操作できます。"
                    + (
                        "連携アプリの管理に戻すので、連携アプリから操作（/clear など）できます。"
                        if r.companion_managed(row.rec)
                        else ""
                    )
                    + "\n\n",
                )
            # いちばん知りたい「何の作業で、どこまで進んでいたか」を次に出す
            t.insert("end", "最後の依頼：\n", "key")
            t.insert("end", head(info.last_user) + "\n\n")
            t.insert("end", "最後の返答（結び）：\n", "key")
            t.insert("end", tail(info.last_assistant) + "\n\n")
            # 要約行と重なる名前・権限・作業フォルダはここには出さない
            if (
                row.opened_web
                if row.opened_web is not None
                else via_companion(row.rec, args)
            ):
                body = r.companion_body(row.rec, info, quiet=True)
                ask = [
                    f"プロジェクト {body['project']}",
                    (
                        "バックグラウンド（0）"
                        if body["win_session"] == "0"
                        else "デスクトップ（1）"
                    ),
                    {"admin": "管理者の権限", "standard": "通常の権限"}.get(
                        body.get("elevation", ""), "権限は連携アプリの既定"
                    ),
                ]
                if body.get("permission_mode"):
                    ask.append(f"権限モード {body['permission_mode']}")
                cmd_lines = [
                    (
                        "連携アプリに頼む内容",
                        "・".join(ask) + " で、この会話を再開",
                    ),
                    (
                        "連携アプリが応答しない・断ったときのコマンド",
                        "claude " + subprocess.list2cmdline(args),
                    ),
                ]
            else:
                cmd_lines = [
                    ("実行するコマンド", "claude " + subprocess.list2cmdline(args))
                ]
            lines = cmd_lines + [
                ("セッション ID", row.rec["session_id"]),
                ("最後のやりとり", r.fmt_time(row.last_time)),
                ("プロセスを最後に確認", r.fmt_time(row.rec.get("last_seen"))),
            ]
            for k, v in lines:
                t.insert("end", f"{k}：", "key")
                t.insert("end", f"{v}\n")
        t.configure(state="disabled")

    def show_sep_hint(self, sep: str) -> None:
        """キー操作で区切りの行に止まったときの案内。"""
        t = self.detail
        t.configure(state="normal")
        t.delete("1.0", "end")
        if sep == SEP_LAST:
            self.detail_frame.configure(text="前回の終了時に稼働")
            t.insert(
                "end",
                # 起動中はまとめての付け外しも効かないので、そう書く（過去分と同じ。
                # 31回目の評価）
                ("起動中は付け外しできません。起動が終わると、" if self.busy else "")
                + "左端の印をクリックするか、スペースキーで、前回分のチェックをまとめて"
                "付け外しできます（1件でも付いていれば全部外し、無ければ付けます）。\n",
            )
        else:
            self.detail_frame.configure(text="以前に終了したもの")
            t.insert(
                "end",
                # 起動中は切り替えが効かないので、そう書く（行は「起動中」とだけ出すので、
                # 説明はここで書く。29・30回目の評価）。後ろの文と「表示・非表示」を
                # 重ねない（31回目の評価）
                ("起動中は切り替えられません。起動が終わると、" if self.busy else "")
                + "スペースキーかクリックで、前回より前に閉じたもの"
                f"（過去 {r.HISTORY_DAYS} 日）を表示・非表示にできます。\n",
            )
        t.configure(state="disabled")


class _Rect(ctypes.Structure):
    _fields_ = [(n, ctypes.c_long) for n in ("left", "top", "right", "bottom")]


def work_area() -> tuple[int, int, int] | None:
    """画面の作業領域（タスクバーを除く）の左端・上端と、窓枠を除いて使える高さ。

    winfo_screenheight はタスクバーもタイトルバーも含むので、そこから決めた高さでは
    下のボタン列がタスクバーの裏に隠れることがあった（12回目の評価）。
    取れなければ None。
    """
    try:
        rect = _Rect()
        user32 = ctypes.windll.user32
        if not user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
            return None  # SPI_GETWORKAREA
        # タイトルバー＋上下の枠（SM_CYCAPTION・SM_CYSIZEFRAME・SM_CXPADDEDBORDER）
        chrome = user32.GetSystemMetrics(4) + 2 * (
            user32.GetSystemMetrics(33) + user32.GetSystemMetrics(92)
        )
        return rect.left, rect.top, rect.bottom - rect.top - chrome - 8
    except (AttributeError, OSError):
        return None


def enable_dpi_awareness() -> None:
    """高解像度の画面で文字がぼやけたり拡大されてはみ出したりしないようにする。"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass


def log_callback_exception(exc_type, exc, tb) -> None:
    """tk のボタン処理・after 等の例外をログへ残す（画面は動き続ける）。"""
    r.log.error("画面の処理で例外が起きました", exc_info=(exc_type, exc, tb))


def run_gui(startup: bool = False) -> int:
    """復元画面を開く。中で例外が起きたらログに残し、r.GUI_FAILED_CODE で終わる。

    常駐はこの終了コードのときだけ画面を出し直す（人がタスクマネージャーで閉じた
    ときの終了コード 1 とは分けるため）。
    """
    try:
        return _run_gui(startup)
    except Exception:
        r.log.exception("復元画面が途中で失敗しました")
        return r.GUI_FAILED_CODE


def _run_gui(startup: bool) -> int:
    lock = r.single_instance("gui")
    if lock is None:
        return 0  # 既に開いている
    if startup:
        if not any(c.checked for c in r.gather_candidates().candidates):
            return 0  # 出すものが無ければ黙って終わる
    enable_dpi_awareness()
    root = tk.Tk()
    # ボタンの処理等の例外を stderr ではなくログへ。常駐は stderr に例外が残っていると
    # 「起動の途中で落ちた」とみなすので、その後に外から閉じたのを取り違えないため
    root.report_callback_exception = log_callback_exception
    app = ResumerApp(root, startup)
    app.lock = lock
    bring_to_front(root, startup)
    root.mainloop()
    return 0


def bring_to_front(root: tk.Tk, startup: bool) -> None:
    """窓を前面に出す。

    ログオン時の画面は、あとから起動するほかのスタートアップのアプリに隠されないよう、
    常に手前（topmost）に置く。復元を始めたとき・自動の復元を
    止めたときに外す（ResumerApp.release_topmost。開いたターミナルを裏に隠さないため）。
    確認の窓・エラーの窓は主窓が持ち主（transient・parent）なので、主窓より手前に出る。
    手で開いたときは、ほかの作業の邪魔にならないよう最初だけ手前に出す。
    """
    root.lift()
    root.attributes("-topmost", True)
    if not startup:
        root.after(1500, lambda: root.attributes("-topmost", False))
    root.focus_force()
