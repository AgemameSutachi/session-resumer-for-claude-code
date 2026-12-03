"""復元画面（pywebview・WebView2）。

tkinter 版（resumer_gui.py）と同じ働きを、HTML/CSS/JS の画面で行う。
状態と決まりは窓に触れない ``Controller`` に置き、JS からの口は ``Api`` にまとめる。
JS（ui/app.js）は Python が組んだ表示（view）を描き、操作を Api へ渡すだけにする。

約束（pywebview の窓で固まらないための6つ）:
    * 外からの入口（Api のメソッド・裏のスレッドの戻り・刻み）だけが1つの鍵を取る。
      Controller の中の手続きは鍵を取らない。
    * 窓を動かす呼び出し（evaluate_js・destroy・hide・show・on_top）は鍵を外してから行う。
      Controller はそれを ``effects`` に積むだけで、Api が鍵を外してから実行する。
    * 確認の窓は全部 HTML の中（案B）。既定は呼び出し側が決めた番号。
    * 窓が出ている間（modal）は自動の復元を押さない。数は answer と page_ready で必ず戻す。
    * 閉じるときの流れ（起動中は隠して待つ）・終了コード・stderr の約束は tkinter 版と同じ。
    * 起動のスレッドは daemon にしない（webview.start() の後で join する）。
"""

from __future__ import annotations

import ctypes
import functools
import json
import logging
import math
import os
import queue
import subprocess
import threading
import time

import resumer as r

# 窓に依らない部品は tkinter 版のものをそのまま使う（言葉と判定を食い違わせないため）。
# resumer_gui は import のときに tkinter を読むが、画面は作らないので害は無い
from resumer_gui import (  # noqa: F401
    AUTO_RESTORE_SEC,
    AUTO_RETRY_MAX,
    AUTO_RETRY_SEC,
    CHECK_DONE,
    CHECK_NA,
    CHECK_OFF,
    CHECK_ON,
    CHECK_PART,
    COLOR_DONE,
    COLOR_NG,
    COLOR_NOTE,
    COLOR_OK,
    COLOR_SUB,
    CONFIRM_OVER,
    EndedReader,
    SEP_ENDED,
    SEP_LAST,
    ST_BUSY,
    ST_DONE,
    ST_ENDED,
    ST_LAST,
    ST_PENDING,
    ST_SAME,
    Row,
    TranscriptCache,
    build_row,
    head,
    load_rows,
    one_line,
    permission_text,
    row_time_prompt,
    rows_to_load_at_reload,
    short_folder,
    tail,
    via_companion,
    where_long,
    where_text,
)

HERE = os.path.dirname(os.path.abspath(__file__))
UI_INDEX = os.path.join(HERE, "ui", "index.html")

# SetWindowPos の印（常に手前の付け外し）
_HWND_TOPMOST = -1
_HWND_NOTOPMOST = -2
_SWP_TOPMOST_ONLY = 0x0001 | 0x0002 | 0x0010 | 0x4000  # NOSIZE|NOMOVE|NOACTIVATE|ASYNC


def set_topmost(win, on: bool) -> None:
    """窓の「常に手前」を付け外しする（窓のスレッドの外から呼んでよい）。

    pywebview 6.2.1 の ``window.on_top = …`` は、窓のスレッドへ回さずに Form.TopMost を
    直接書く。pythonnet はプロパティの書き込みの間 GIL を手放さないので、GIL を持ったまま
    SetWindowPos が窓のスレッドの返事を待ち、窓のスレッドは evaluate_js の中の Python を
    走らせるために GIL を待って、両方が止まる（12/01 第3回・py-spy で実測）。
    そこで窓のハンドルへ ctypes で SetWindowPos を送る（ctypes は呼び出しの間 GIL を手放す。
    ASYNC で窓のスレッドの返事も待たない）。本物の窓でない（試験の偽物）・まだ作られていない
    ときは pywebview に任せる。
    """
    form = getattr(win, "native", None)
    if form is None:
        win.on_top = on
        return
    if not form.IsHandleCreated:
        return  # 作られる前（窓のスレッドの中の一瞬だけで、実際には通らない）。頼みは捨てる
    hwnd = form.Handle.ToInt64()
    if not ctypes.windll.user32.SetWindowPos(
        ctypes.c_void_p(hwnd),
        ctypes.c_void_p(_HWND_TOPMOST if on else _HWND_NOTOPMOST),
        0,
        0,
        0,
        0,
        _SWP_TOPMOST_ONLY,
    ):
        raise ctypes.WinError()


# 色の定数 → CSS の印（JS は印だけを知る）
COLOR_CLASS = {
    COLOR_OK: "ok",
    COLOR_NG: "ng",
    COLOR_SUB: "sub",
    COLOR_NOTE: "note",
    COLOR_DONE: "done",
}

# loaded（頁の読み込み）を待つ番犬の秒数（K1: WebView2 を作れないと loaded が来ずに固まる）
LOADED_TIMEOUT_SEC = 25
# 番犬が destroy しても start() が戻らないときに、さらに待つ秒数（その後はプロセスを終える）
DESTROY_GRACE_SEC = 5
# 刻み（自動の復元・遅らせた処理）の間隔
TICK_SEC = 0.25
# 手で開いたときに手前に置く秒数
MANUAL_TOP_SEC = 1.5
# 全部 Windows Terminal で開けたとき、閉じるまで待つ秒数
CLOSE_DELAY_SEC = 1.2
# 記録を始めてから確かめるまでの秒数
DAEMON_CHECK_SEC = 5.0
# 閉じる手続き（窓のスレッド）が鍵を待つ上限の秒数
CLOSING_LOCK_SEC = 5.0
# 窓が閉じた後、run_gui が起動の作業の終わりを待つ上限の秒数（連携アプリ経由は
# 数分かかる）。過ぎたらログに書いて run_gui は戻るが、起動のスレッドは daemon でないので、
# プロセスはその終わりまで残る（起動を途中で殺さないため）
JOIN_TIMEOUT_SEC = 900.0
# 過去分を裏で読んでいる間、読めた分を画面へ押し出す間隔（秒。一覧が長いと表示が重い）
READ_PUSH_SEC = 1.0


class Controller:
    """復元画面の状態と決まり（窓に触れない）。

    tkinter 版の ResumerApp の状態と手続きを同じ名前で写したもの。窓の部品を直に
    いじっていた所は、表示（``view()``）を組む材料として状態に持ち、窓を動かす所は
    ``effects`` に積む。確認の窓は ``ask`` で問いを積み、答えは ``answer`` で受ける。

    clock: 残り時間を数える時計（既定は time.monotonic）。wall: 壁の時計（time.time）。
    launcher: 起動の関数（既定は r.launch）。start_thread: スレッドを作って走らせる関数。
    popen: 常駐を起こす関数（既定は subprocess.Popen）。
    """

    def __init__(
        self,
        startup: bool,
        clock=time.monotonic,
        wall=time.time,
        launcher=None,
        start_thread=None,
        popen=None,
        auto_start: bool = True,
    ):
        self.startup = startup
        self.clock = clock
        self.wall = wall
        self.launcher = launcher
        self.start_thread = start_thread or _start_worker
        self.popen = popen
        self.rows: dict[str, Row] = {}
        self.ov: r.Overview | None = None
        self.show_ended: bool | None = None  # None = まだ決めていない（初回に決める）
        self.busy = False  # 復元の起動中か
        self.sync = False  # True なら起動をスレッドにしない（試験用）
        # 以下の10個の集合の意味は tkinter 版（resumer_gui.ResumerApp.__init__）と同じ
        self.touched: set[str] = set()
        self.running_at_load: set[str] = set()
        self.ack_same: set[str] = set()
        self.opened_names: set[str] = set()
        self.opened_sids: set[str] = set()
        self.excluded_sids: set[str] = set()
        self.row_taken: dict[str, set[str]] = {}
        self.same_at_load: set[str] = set()
        self.unchecked_at_reload: set[str] = set()
        self.passed_names: set[str] = set()
        self.lock = None  # 多重起動防止のハンドル（run_gui が渡す）
        self.hidden_busy = False  # 起動中に閉じられ、窓を隠して待っている
        # 確認の窓・エラーの窓を開いている数（その間は自動の復元を押さない）
        self.modal = 0
        # 開いている問い: id → (続きの手続き, 問いの中身)
        self.pending: dict[int, tuple] = {}
        self._next_ask = 1
        # 次に画面へ渡す問い（Api が戻り値か evaluate_js で渡す）
        self.outbox: list[dict] = []
        # 窓を動かす頼み（Api が鍵を外してから実行する）
        self.effects: list[tuple] = []
        # 表示の材料
        self.selected: str | None = None
        self.visible: list[str] = []  # 一覧に出ている行（区切りの行を含む）の順
        self.result_text = ""
        self.result_color = COLOR_OK
        self.status_text = ""
        self.status_color = COLOR_SUB
        self.start_btn_shown = False
        self.detail_title = "選択中の行"
        self.detail: list[list] = []  # [文, [印…]] の並び
        self.auto_on = False
        self.auto_deadline = 0.0
        self.auto_tries = 0
        self.auto_prefix = ""
        # 遅らせた処理の時刻（clock の値。None なら無し）
        self.close_at: float | None = None
        self.daemon_check_at: float | None = None
        self.untop_at: float | None = None
        self.closed = False  # destroy を頼んだ（以後の遅らせた処理はしない）
        # 会話ログの場所の表と読んだ結果の控え・過去分を裏で少しずつ読む仕事。
        # 読む行は鍵の中で決め、読みは裏のスレッド（鍵の外）、反映は刻み（鍵の中）で行う
        self.cache = TranscriptCache()
        self.reader: EndedReader | None = None
        self.start_reader = _start_reader  # 試験で差し替える
        self._read_push_at = 0.0
        self.reload()
        if startup and auto_start:
            self.start_auto()

    # ---- 窓を動かす頼み ----------------------------------------------------

    def effect(self, *e) -> None:
        self.effects.append(e)

    def destroy(self) -> None:
        """窓を閉じる（保険として、先に隠れている旗を倒す）。"""
        self.stop_ended_read()
        self.hidden_busy = False
        self.closed = True
        self.close_at = None
        self.effect("destroy")

    # ---- 確認の窓（案B） ---------------------------------------------------

    def ask(
        self,
        text: str,
        choices: list[str],
        default: int,
        cont,
        recommend: bool = True,
        kind: str = "ask",
    ) -> int:
        """問いを積む。答えは answer(id, choice) で cont(choice) に渡る。

        既定のボタン（default）は開いたときにフォーカスし、Enter はフォーカスのある
        ボタン、無ければ既定を押す。Esc と × は None（取り消し）。
        recommend: 既定のボタンに「（おすすめ）」を付けるか。
        """
        qid = self._next_ask
        self._next_ask += 1
        q = {
            "id": qid,
            "kind": kind,
            "title": r.APP_TITLE,
            "text": text,
            "choices": [
                label + ("（おすすめ）" if i == default and recommend else "")
                for i, label in enumerate(choices)
            ],
            "default": default,
        }
        self.pending[qid] = (cont, q)
        self.modal += 1
        self.outbox.append(q)
        return qid

    def confirm(self, text: str, ok_label: str, cont, cancel_label: str = "やめる"):
        """2択の確認（既定は取り消し＝1）。cont(True/False) を呼ぶ。"""
        return self.ask(
            text,
            [ok_label, cancel_label],
            1,
            lambda ans: cont(ans == 0),
            recommend=False,
        )

    def show_error(self, text: str) -> None:
        """エラーの窓。出している間は確認の窓と同じく数え、閉じたら自動の復元を延ばす。"""

        def done(_ans):
            self.defer_auto()

        self.ask(text, ["OK"], 0, done, recommend=False, kind="error")

    def answer(self, qid: int, choice) -> None:
        """問いの答え（None は取り消し）。数を1引いてから続きを呼ぶ。"""
        item = self.pending.pop(qid, None)
        if item is None:
            return  # 取り消し済み（page_ready で片付けた）・二重の答え
        self.modal = max(0, self.modal - 1)
        cont, q = item
        if not isinstance(choice, int) or not 0 <= choice < len(q["choices"]):
            choice = None
        cont(choice)

    def page_ready(self) -> None:
        """頁を開いた（開き直した）。残っている問いは取り消しとして片付け、数を 0 に戻す。"""
        items = list(self.pending.values())
        self.pending.clear()
        self.outbox.clear()
        self.modal = 0
        for cont, _q in items:
            try:
                cont(None)
            except Exception:
                r.log.exception("取り消した問いの後始末で例外が起きました")
            # 片付けの途中で積まれた問いは出さない（頁が開き直したので取り消しのまま）
            self.pending.clear()
            self.outbox.clear()
            self.modal = 0

    # ---- 放置されたときの自動復元（ログオン時の画面だけ） -------------------

    def start_auto(self, seconds: float = AUTO_RESTORE_SEC) -> None:
        """ログオン時の画面は、一定時間後にチェックしたものを自動で復元する（tkinter 版と同じ）。"""
        if not self.checked_rows():
            return
        self.auto_on = True
        self.auto_deadline = self.clock() + seconds

    def cancel_auto(self, quiet: bool = False) -> None:
        """自動の復元を終える。「自動で復元しない」で止めたときは結果の欄に残す。"""
        if not self.auto_on:
            return
        self.auto_on = False
        self.release_topmost()
        if not quiet:
            n = len(self.checked_rows())
            msg = "自動の復元を止めました。" + (
                f"開くときは「チェックした {n} 件を復元」を押してください。"
                if n
                else "開くときはチェックを付けてから「復元」を押してください。"
            )
            if self.auto_tries:
                msg += (
                    f"（自動で {self.auto_tries} 回試しましたが、動いているセッションを"
                    "確かめられませんでした）"
                )
            before = self.result_text
            if self.auto_prefix and before.startswith(self.auto_prefix):
                before = before[len(self.auto_prefix) :]
            color = self.result_color
            if not before:
                self.set_result(msg, COLOR_SUB)
            elif color == COLOR_NG:
                self.set_result(msg + "\n" + before, color)
            else:
                self.set_result(before + "\n" + msg, color)

    def release_topmost(self) -> None:
        """「常に手前」を外す（開いたターミナルがこの画面の裏に出ないように）。"""
        self.untop_at = None
        self.effect("on_top", False)

    def defer_auto(self) -> None:
        """確認の窓で「やめる」を選んだ直後に、時間切れで自動で押さないよう少し延ばす。"""
        if self.auto_on:
            self.auto_deadline = max(self.auto_deadline, self.clock() + 30)

    def auto_left(self) -> int:
        """残り秒数（切り上げ。5:00 から始まり、0:01 の次に押す）。"""
        return math.ceil(self.auto_deadline - self.clock())

    def auto_view(self) -> dict | None:
        """帯の残り時間と文（tkinter 版の auto_text と同じ言葉）。"""
        if not self.auto_on:
            return None
        left = max(0, self.auto_left())
        n = len(self.checked_rows())
        text = (
            (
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
        return {
            "time": f"{left // 60}:{left % 60:02d}",
            "text": text,
            "urgent": left <= 30,
        }

    def tick_auto(self) -> bool:
        """時間が来たかを見る。何かしたら True（表示を押し出す）。"""
        if not self.auto_on:
            return False
        if math.ceil(self.auto_deadline - self.clock()) > 0:
            return False
        if self.busy or self.modal:
            # 起動の途中・確認やエラーの窓を出している間は押さない。終わってから押す
            return False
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
        return True

    def tick(self) -> bool:
        """刻み（自動の復元・遅らせた処理）。何かしたら True。"""
        if self.closed:
            return False
        now = self.clock()
        did = self.tick_read(now)
        if self.untop_at is not None and now >= self.untop_at:
            self.untop_at = None
            self.effect("on_top", False)
        if self.close_at is not None and now >= self.close_at:
            self.close_at = None
            self.destroy()
            return True
        if self.daemon_check_at is not None and now >= self.daemon_check_at:
            if self.busy or self.modal:
                self.daemon_check_at = now + 1.0
            else:
                self.daemon_check_at = None
                self.check_daemon_started()
                did = True
        if self.tick_auto():
            did = True
        return did

    def set_result(self, text: str, color: str) -> None:
        """結果の文を出す（空なら隠す）。"""
        if text and self.auto_prefix:
            text = self.auto_prefix + text
        self.result_text = text
        self.result_color = color

    # ---- データ ----------------------------------------------------------

    def reload(self) -> None:
        """一覧を読み直す（tkinter 版の reload と同じ。開いている問いの数は戻さない）。"""
        if self.busy:
            return
        self.auto_prefix = ""
        keep = {
            sid: row.checked
            for sid, row in self.rows.items()
            if sid in self.touched or row.failed
        }
        prev_checked = {
            sid for sid, row in self.rows.items() if row.checked and row.restorable
        }
        prev_failed = {sid for sid, row in self.rows.items() if row.failed}
        prev_unchecked_same = {
            sid
            for sid, row in self.rows.items()
            if row.restorable
            and not row.checked
            and row.name_running
            and sid not in self.touched
        }
        sel = self.selected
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
            row = build_row(c, self.cache)
            if sid in keep and row.restorable:
                row.checked = keep[sid]
            self.rows[sid] = row
        if self.show_ended is None:
            self.show_ended = not any(x.is_last for x in self.rows.values())
        # その場で末尾まで読むのは要る行だけ（過去分は開いたときに裏で少しずつ読む）
        load_rows(
            rows_to_load_at_reload(
                self.rows,
                prev_checked
                | prev_failed
                | prev_unchecked_same
                | prev_excluded_all
                | ({sel} if sel else set()),
            )
        )
        self.touched &= set(self.rows)
        self.ack_same &= set(self.rows)
        prev_opened = set(self.opened_names)
        prev_passed = set(self.passed_names)
        self.passed_names = set()
        self.opened_names = set()
        self.opened_sids = set()
        self.row_taken = {}
        prev_excluded = self.excluded_sids & set(self.rows)
        self.excluded_sids = set(prev_excluded)
        self.running_at_load = set(ov.running_names) | r.recently_launched_names(
            self.wall()
        )
        unchecked = []
        unchecked_own = []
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
        self.render_tree(sel)
        self.render_header()
        self.update_buttons()

    def names_in_use(self) -> set[str]:
        return self.running_at_load | self.opened_names

    def fresh_names(self) -> dict[str, set[str]] | None:
        """押した時点で使われている名前 → それを使っているセッション ID（取れなければ None）。"""
        used: dict[str, set[str]] = {}
        try:
            for s in r.current_live(r.load_trial_conf()):
                if s.name and s.session_id not in self.opened_sids:
                    used.setdefault(s.name, set()).add(s.session_id)
            for sid, e in r._launched_entries(self.wall()).items():
                name = e.get("name")
                if isinstance(name, str) and name and sid not in self.opened_sids:
                    used.setdefault(name, set()).add(sid)
        except Exception:
            r.log.exception("動いているセッションを取り直せませんでした")
            return None
        return used

    @staticmethod
    def same_now(row: Row, used: dict[str, set[str]]) -> bool:
        sid = row.rec["session_id"]
        names = {n for n, sids in used.items() if sids - {sid}}
        return r.name_running(row.rec, names)

    def fresh_same(self, rows: list[Row], used: dict[str, set[str]]) -> list[Row]:
        return [
            x
            for x in rows
            if self.same_now(x, used) and x.rec["session_id"] not in self.ack_same
        ]

    def retry_phrase(self, rows: list[Row], bulk: bool) -> str:
        """押し直しの案内（押した時点で決める）。"""
        if not rows:
            return "もう一度押してください。"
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
        note = f"（{ST_SAME}）" if row.name_running else ""
        return f"もう一度、次のボタンを押してください：\n「{verb}{note}」"

    def stop_unverified(self, retry: str) -> None:
        self.set_result(
            "いま動いているセッションを確かめられなかったため、開いていません。\n"
            f"少し待って、{retry}\n"
            f"続くときはログを見てください：\n{r.LOG_PATH}",
            COLOR_NG,
        )

    # ---- 一覧の組み立て ----------------------------------------------------

    def render_tree(self, select: str | None = None) -> None:
        """区切りの行つきで、一覧に出す行の順を作り直す。"""
        last = [x for x in self.rows.values() if x.is_last]
        ended = [x for x in self.rows.values() if not x.is_last]
        vis: list[str] = []
        if last:
            vis.append(SEP_LAST)
            vis += [x.rec["session_id"] for x in last]
        if ended:
            vis.append(SEP_ENDED)
            if self.show_ended:
                vis += [x.rec["session_id"] for x in ended]
        self.visible = vis
        self.render_body(select)
        if ended and self.show_ended:
            # まだ読んでいない過去分を、鍵を持ったままにしないよう裏で少しずつ読む
            self.start_ended_read()

    # ---- 過去分の会話ログを裏で読む ----------------------------------------

    def start_ended_read(self) -> None:
        """開いている過去分のうち、まだ読んでいない行を裏のスレッドで読み始める。"""
        if self.reader is not None and not self.reader.stopped:
            return  # 読んでいる途中（同じ読み込みの行）
        rows = [x for x in self.rows.values() if not x.is_last and not x.loaded]
        if not rows:
            return
        self.reader = reader = EndedReader(rows)
        if self.sync:
            # 試験用: その場で全部読む
            reader.run()
            self.apply_read()
            return
        try:
            self.start_reader(reader.run)
        except RuntimeError:
            # スレッドを作れない。読まないまま（「—」のまま・選べば読む）にする
            r.log.exception("会話ログを読むスレッドを作れませんでした")
            self.reader = None

    def apply_read(self) -> bool:
        """裏で読めた分を行へ反映する（鍵の中で呼ぶ）。反映したら True。"""
        reader = self.reader
        if reader is None:
            return False
        did = False
        for row, result in reader.take():
            if self.rows.get(row.rec["session_id"]) is row and row.apply(result):
                did = True
        if did:
            # 読めた行の引数（権限モード）を決め直す（表示と起動を食い違わせない）
            self.update_buttons()
        if reader.finished:
            self.reader = None
            did = True  # 進み具合の文を消す
        return did

    def tick_read(self, now: float) -> bool:
        """刻み: 読めた分を反映し、1秒おき（と読み終えたとき）だけ表示を押し出す。"""
        if self.reader is None:
            return False
        reading = self.reader
        did = self.apply_read()
        if self.reader is None:
            return True
        if did and now - self._read_push_at >= READ_PUSH_SEC:
            self._read_push_at = now
            return True
        return reading is not self.reader

    def stop_ended_read(self) -> None:
        """読んでいる途中ならやめる（閉じる・畳む・読み込み直す）。読めた分は残す。"""
        if self.reader is not None:
            self.reader.stop()
            self.reader = None

    def exists(self, iid: str | None) -> bool:
        return iid is not None and iid in self.visible

    def render_body(self, select: str | None) -> None:
        if not self.rows:
            self.selected = None
            return
        shown = [i for i in self.visible if i in self.rows]
        keep = select and self.exists(select)
        target = select if keep else (shown[0] if shown else None)
        self.selected = target
        self.on_select()

    def ended_sep_values(self) -> tuple:
        ended = [x for x in self.rows.values() if not x.is_last]
        n_checked = sum(1 for x in ended if x.checked and x.restorable)
        if self.busy:
            action = ""
        else:
            action = "クリックで隠す" if self.show_ended else "クリックで表示"
        hint = f"過去 {r.HISTORY_DAYS} 日・{len(ended)} 件"
        if n_checked:
            hint += f"（☑ {n_checked} 件）"
        if self.reader is not None:
            # 開いた過去分を裏で読んでいる間は、進み具合を出す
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

    def last_sep_values(self) -> tuple:
        """「前回の終了時に稼働」の区切りの行（印は全部／一部／無し）。"""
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
        total = len([x for x in self.rows.values() if x.is_last])
        count = f"{len(last)} 件中 {n_on} 件 ☑" if last else f"{total} 件"
        return (
            mark,
            "前回の終了時に稼働",
            "",
            count,
            "",
            "← 左の印で一括付け外し（▣＝一部）",
            "",
        )

    def values(self, row: Row) -> tuple:
        if row.done == ST_PENDING:
            mark = "…"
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

    @staticmethod
    def row_class(row: Row) -> str:
        if row.done == ST_PENDING:
            return "ended"
        if row.done:
            return "done"
        if row.problem or row.failed:
            return "bad"
        return "" if row.is_last else "ended"

    def headline(self) -> str:
        ov = self.ov
        if ov is None:
            return ""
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
        return text

    def render_header(self) -> None:
        """記録の状態の行を決める（見出しと説明は view() で毎回組む）。"""
        ov = self.ov
        if ov.state_error:
            self.status_text = f"● 記録を読めません：{ov.state_error}"
            self.status_color = COLOR_NG
            self.start_btn_shown = False
        elif ov.daemon_ok:
            self.status_text = (
                f"● 記録中：いま {len(ov.running_ids)} 件が実行中（最終確認 "
                f"{r.fmt_time(ov.last_tick)}）。このまま再起動しても、この画面から戻せます。"
            )
            self.status_color = COLOR_OK
            self.start_btn_shown = False
        else:
            self.status_text = "● 記録が止まっています。このまま再起動すると、いま動いているセッションは復元できません。"
            self.status_color = COLOR_NG
            self.start_btn_shown = True

    def subheader(self) -> str:
        if not self.rows:
            return ""
        # 折り返しは画面（CSS）に任せ、意味の区切りだけ改行する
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
            note += (
                "\n赤字は開けない・開けなかったもの。理由は状態の列と下の欄に出ます"
                "（開けなかったものは、もう一度「復元」を押すと開き直します）。"
            )
        if self.startup:
            note += "\nこの画面を閉じても、デスクトップの「Claudeセッション復元」からいつでも開けます。"
        return note

    def empty_text(self) -> str:
        n = len(self.ov.running_ids) if self.ov else 0
        if self.ov and self.ov.daemon_ok:
            return (
                f"いま {n} 件が実行中です。\n再起動後のログオン時に、ここから戻せます。"
            )
        return (
            f"いま {n} 件が実行中です。\n上の「記録を始める」を押すと、"
            "再起動後にここから戻せます。"
        )

    def checked_rows(self) -> list[Row]:
        return [x for x in self.rows.values() if x.checked and x.restorable]

    def selected_row(self) -> Row | None:
        return self.rows.get(self.selected) if self.selected else None

    # ---- 操作 ------------------------------------------------------------

    def toggle(self, sid: str) -> None:
        if self.busy:
            return
        row = self.rows.get(sid)
        if not row or not row.restorable:
            return
        row.checked = not row.checked
        self.touched.add(sid)
        self.note_ack(row)
        self.on_select()

    def toggle_ended(self) -> None:
        if self.busy:
            return
        self.show_ended = not self.show_ended
        if self.show_ended:
            # 開くときは場所の表を作り直す（まだ読んでいない行が、読み込みの後に
            # 別のフォルダへ移った会話ログを拾うため。「会話ログがありません」の行は
            # 再読み込みまで変わらない）
            self.cache.renew()
        else:
            self.stop_ended_read()  # 畳んだら読むのをやめる（読めた分は残す）
        self.render_tree(self.selected)
        self.render_header()

    def select(self, iid: str | None) -> None:
        """行を選ぶ（JS のクリック・上下キー）。一覧に無い行は選ばない。"""
        if iid is not None and not self.exists(iid):
            return
        self.selected = iid
        self.on_select()

    def move(self, step, page: int = 10) -> None:
        """選ぶ行を相対で動かす（上下キー・PageUp/Down・Home/End）。

        JS が手元の一覧で次の行を決めると、古い表示を元に動かしてしまうことがあるので、
        いまの一覧の順（visible）で Python が決める。区切りの行にも止まる（tkinter 版と同じ）。
        """
        vis = self.visible
        if not vis:
            return
        i = vis.index(self.selected) if self.selected in vis else -1
        page = max(1, page)
        if step == "home":
            j = 0
        elif step == "end":
            j = len(vis) - 1
        else:
            n = {"page_down": page, "page_up": -page}.get(step, step)
            try:
                n = int(n)
            except (TypeError, ValueError):
                return
            j = 0 if i < 0 else max(0, min(len(vis) - 1, i + n))
        if vis[j] != self.selected:
            self.select(vis[j])

    def on_click(self, iid: str | None, on_check: bool) -> None:
        if not iid:
            return
        if iid == SEP_ENDED:
            self.toggle_ended()
            return
        if iid == SEP_LAST:
            if on_check:
                self.toggle_last()
            else:
                # 区切りの行を選んで、できることを詳細欄に案内する
                self.select(SEP_LAST)
            return
        # tkinter ではクリックで行が選ばれてから切り替わる
        self.select(iid)
        if on_check:
            self.toggle(iid)

    def on_double(self, iid: str | None, on_check: bool) -> None:
        """ダブルクリックの2回目（1回目は on_click 済み）。印の上だけ、もう一度切り替える。"""
        if not iid or iid == SEP_ENDED:
            return
        if iid == SEP_LAST:
            if on_check:
                self.toggle_last()
            return
        if iid in self.rows and on_check:
            self.toggle(iid)

    def on_return(self) -> None:
        if self.selected in (SEP_LAST, SEP_ENDED):
            self.on_space()
            return
        self.restore_checked()

    def on_space(self) -> None:
        sid = self.selected
        if sid == SEP_ENDED:
            self.toggle_ended()
        elif sid == SEP_LAST:
            self.toggle_last()
        elif sid:
            self.toggle(sid)

    def on_escape(self) -> None:
        # ログオン時の画面は、反射的な Esc で閉じてしまわないようにする
        if not self.startup:
            self.close()

    def on_select(self) -> None:
        row = self.selected_row()
        if row is not None:
            row.load()  # 選んだ行は、まだ読んでいなければここで読む
        self.update_buttons()
        if self.selected in (SEP_LAST, SEP_ENDED):
            self.show_sep_hint(self.selected)
        else:
            self.show_detail(self.selected_row())

    def note_ack(self, row: Row) -> None:
        sid = row.rec["session_id"]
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
            if row.checked != value or not value:
                self.touched.add(row.rec["session_id"])
            if row.checked != value:
                row.checked = value
                self.note_ack(row)
        self.on_select()

    def _current(self, rows: list[Row]) -> list[Row]:
        """問いを出した後も一覧に残っている行だけ（読み直しで作り直された行は除く）。"""
        return [x for x in rows if self.rows.get(x.rec["session_id"]) is x]

    def last_to_check(self, cont) -> None:
        """前回分をまとめてチェックするときの対象を決め、cont(rows または None) を呼ぶ。

        同じ名前のものが動いている行は、含めるかを確かめる（tkinter 版と同じ問い）。
        問いを取り消したら、ほかの問いと同じく自動の復元を 30 秒延ばす（期限の後に
        取り消した直後に自動で押すと、やめたい人の意図に反する）。
        """
        last = [x for x in self.rows.values() if x.is_last and x.restorable]
        same = [x for x in last if x.name_running and not x.checked]
        if not same:
            cont(last)
            return
        rest = [x for x in last if x not in same]

        def after(rows):
            if rows is None:
                self.defer_auto()
            # 答えを待つ間に状態が変わっていないか確かめ直す
            if rows is None or self.busy:
                cont(None)
                return
            cont(self._current(rows))

        if not rest:
            self.confirm(
                "前回分はすべて、同じ名前のセッションがすでに動いています。\n"
                "同じ作業が二重に動くことがあります。それでもチェックを付けますか？",
                "同じ名前のものにもチェック",
                lambda ok: after(last if ok else None),
            )
            return
        if all(x.checked for x in rest):
            self.confirm(
                "同じ名前のもの以外は、すでにチェックしてあります。\n"
                f"残りの {len(same)} 件は、同じ名前のセッションがすでに動いています。"
                "それらにもチェックを付けますか？",
                "同じ名前のものにもチェック",
                lambda ok: after(last if ok else None),
            )
            return

        def picked(ans):
            after(rest if ans == 0 else (last if ans == 1 else None))

        self.ask(
            f"前回分のうち {len(same)} 件は、同じ名前のセッションがすでに動いています。\n"
            "それらにもチェックを付けると、同じ作業が二重に動くことがあります。",
            [
                "同じ名前のもの以外にチェック",
                "同じ名前のものも含めてチェック",
                "やめる",
            ],
            0,
            picked,
        )

    def select_last(self) -> None:
        if self.busy:
            return
        self.last_to_check(lambda rows: rows is not None and self.set_rows(rows, True))

    def select_none(self) -> None:
        if self.busy:
            return
        self.set_rows(list(self.rows.values()), False)

    def toggle_last(self) -> None:
        if self.busy:
            return
        last = [x for x in self.rows.values() if x.is_last and x.restorable]
        if any(x.checked for x in last):
            self.set_rows(last, False)
            return
        self.last_to_check(lambda rows: rows is not None and self.set_rows(rows, True))

    def update_plan(self) -> None:
        """各行で実際に渡す引数と「名前なしで開く」を決め直す（tkinter 版と同じ）。"""
        taken = self.names_in_use()

        def for_row(base: set[str], row: Row) -> set[str]:
            name = r._name_in(r.resume_args(row.rec, None))
            if not name:
                return base
            if row.name_running or name in self.opened_names:
                return base | {name}
            return base - {name}

        checked = self.checked_rows()
        # 開くものは権限モードを引き継ぐので、まだ読んでいなければここで読む（保険）
        load_rows(checked)
        planned: dict[str, list[str]] = {}
        given: set[str] = set()
        for x in checked:
            a = r.resume_args(x.rec, x.info, for_row(taken, x) | given)
            planned[x.rec["session_id"]] = a
            if r._name_in(a):
                given.add(r._name_in(a))
        for sid, row in self.rows.items():
            own = (
                self.row_taken[sid] | self.opened_names
                if sid in self.row_taken
                else taken
            )
            single = r.resume_args(row.rec, row.info, for_row(own, row))
            args = single if sid in self.row_taken else (planned.get(sid) or single)
            would = r._name_in(r.resume_args(row.rec, row.info))
            row.drops_name = bool(would) and not r._name_in(args)
            row.args = args
            row.single_differs = r._name_in(single) != r._name_in(args)

    def update_buttons(self) -> None:
        """引数を決め直す（ボタンの文字は view() で組む）。"""
        self.update_plan()

    def buttons(self) -> dict:
        """ボタンの文字と押せるか（tkinter 版の update_buttons と同じ決まり）。"""
        n = len(self.checked_rows())
        restore = {
            "text": f"チェックした {n} 件を復元" if n else "復元",
            "enabled": bool(n) and not self.busy,
        }
        row = self.selected_row()
        name = ""
        if row:
            name = r.tab_title(row.rec, row.info)
            if len(name) > 14:
                name = name[:13] + "…"
        single = {"text": "", "enabled": False}
        if row and row.restorable:
            verb = (
                "この行だけ開く"
                if row.how == r.HOW_TERMINAL
                else "この行だけ画面を出さずに再開"
            )
            note = f"（{ST_SAME}）" if row.name_running else ""
            single = {"text": f"{verb}{note}", "enabled": not self.busy}
        elif row and row.done == ST_PENDING:
            single["text"] = f"「{name}」は起動を確認中です"
        elif row and row.done:
            single["text"] = f"「{name}」は実行中です"
        elif row:
            single["text"] = f"「{name}」は開けません"
        else:
            single["text"] = "行を選ぶと1件だけ開けます"
        has_last = any(x.is_last and x.restorable for x in self.rows.values())
        return {
            "restore": restore,
            "single": single,
            "all": {"enabled": has_last and not self.busy},
            "none": {"enabled": bool(n) and not self.busy},
            "reload": {"enabled": not self.busy},
            "start": {"enabled": not self.busy, "shown": self.start_btn_shown},
            "close": {"enabled": True},
            "ops": bool(self.rows),
        }

    def restore_checked(self, auto: bool = False) -> None:
        """チェックした行を開く（auto: 放置による自動の復元。確認の窓は出さない）。"""
        if self.busy:
            return
        rows = self.checked_rows()
        if not rows:
            return
        if not auto:
            self.auto_prefix = ""
        names = self.fresh_names()
        if names is None:
            if auto and self.auto_tries < AUTO_RETRY_MAX:
                self.auto_tries += 1
                self.effect("on_top", True)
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
        if same and auto:
            self._restore_counted(
                [x for x in rows if x not in same], same, auto=True, asked=False
            )
            return
        if not same:
            self._restore_counted(rows, [], auto=auto, asked=False)
            return
        shown = "、".join(r.tab_title(x.rec, x.info) for x in same[:5]) + (
            " ほか" if len(same) > 5 else ""
        )
        note = (
            "同じ作業が二重に動くことがあります（開くときは、あなたが付けた名前"
            "（-n）は付けずに開きます）。"
        )
        if len(same) == len(rows):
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

            def after_all(ok):
                if not ok:
                    self.defer_auto()
                    return
                self._restore_counted(rows, [], auto=False, asked=True)

            self.confirm(text, ok_label, after_all)
            return
        rest = len(rows) - len(same)

        def after_some(ans):
            if ans is None or ans == 2:
                self.defer_auto()
                return
            if ans == 0:
                self._restore_counted(
                    [x for x in rows if x not in same], same, auto=False, asked=True
                )
            else:
                self._restore_counted(rows, [], auto=False, asked=True)

        self.ask(
            f"チェックしたうち {len(same)} 件は、この一覧を読み込んだあとで"
            f"同じ名前のセッションが動き出しました（{shown}）。\n" + note,
            [
                f"同じ名前のもの以外の {rest} 件を開く",
                "同じ名前のものも含めて開く",
                "やめる",
            ],
            0,
            after_some,
        )

    def _restore_counted(
        self, rows: list[Row], excluded_rows: list[Row], auto: bool, asked: bool
    ) -> None:
        """件数の確認（同じ名前の問いで絞った後の件数）から先。

        asked: 問いに答えた後に呼ばれた。答えを待つ間に状態が変わっていないか確かめ直す。
        """
        if asked:
            if self.busy:
                return
            rows = [x for x in self._current(rows) if x.checked and x.restorable]
            excluded_rows = self._current(excluded_rows)
            if not rows and not excluded_rows:
                return
        if not auto and len(rows) > CONFIRM_OVER:

            def after(ok):
                if not ok:
                    self.defer_auto()
                    return
                if self.busy:
                    return
                self._restore_go(
                    [x for x in self._current(rows) if x.checked and x.restorable],
                    self._current(excluded_rows),
                )

            self.confirm(
                f"{len(rows)} 件を一度に開きます。PC が重くなることがあります。",
                f"{len(rows)} 件を開く",
                after,
            )
            return
        self._restore_go(rows, excluded_rows)

    def _restore_go(self, rows: list[Row], excluded_rows: list[Row]) -> None:
        """除外した行を反映して起動を始める（tkinter 版の restore_checked の後半）。"""
        excluded = [r.tab_title(x.rec, x.info) for x in excluded_rows]
        for x in excluded_rows:
            sid = x.rec["session_id"]
            x.checked = False
            x.name_running = True
            self.touched.add(sid)
            self.excluded_sids.add(sid)
        if not rows:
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
        self.cancel_auto(quiet=True)
        self.do_restore(rows, close_when_done=True, excluded=excluded)

    def restore_selected(self) -> None:
        if self.busy:
            return
        row = self.selected_row()
        if not row or not row.restorable:
            return
        self.auto_prefix = ""
        names = self.fresh_names()
        if names is None:
            self.stop_unverified(self.retry_phrase([row], False))
            return
        now_same = self.same_now(row, names)
        sid = row.rec["session_id"]
        self.row_taken[sid] = {n for n, sids in names.items() if sids - {sid}}
        if row.name_running != now_same:
            row.name_running = now_same
        self.on_select()
        if not now_same:
            self.do_restore([row], close_when_done=False)
            return

        def after(ok):
            if not ok:
                self.row_taken.pop(sid, None)
                self.on_select()
                self.defer_auto()
                return
            if self.busy or self.rows.get(sid) is not row or not row.restorable:
                return
            self.do_restore([row], close_when_done=False)

        self.confirm(
            f"『{row.rec.get('name')}』という名前のセッションがすでに動いています。\n"
            "同じ作業が二重に動くことがあります。\n"
            "（開くときは、あなたが付けた名前（-n）は付けずに開きます）",
            "名前を付けずに開く",
            after,
        )

    def do_restore(
        self, rows: list[Row], close_when_done: bool, excluded: list[str] = ()
    ) -> None:
        """復元を始める。起動は別のスレッドで行い、終わったら on_done が呼ばれる。

        スレッドの終わりは Api が鍵を取って finish_restore を呼ぶ（JS のタイマーに任せない）。
        """
        if self.busy:
            return
        # 開くものは会話ログ（権限モード・題名）を読んでから渡す（保険。ふつうは読み済み）
        load_rows(rows)
        retry = self.retry_phrase(rows, close_when_done)
        self.busy = True
        self.release_topmost()
        hidden = any(x.how != r.HOW_TERMINAL for x in rows)
        web = any(via_companion(x.rec, x.args or None) for x in rows)
        self.set_result(
            "開いています…"
            + (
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
        self.on_select()
        items = [(x.rec, x.info) for x in rows]
        box: dict = {}
        launcher = self.launcher or r.launch

        def work():
            try:
                box["res"] = launcher(items)
            except Exception as e:
                r.log.exception("復元に失敗")
                box["err"] = e

        def finish():
            self.finish_restore(rows, close_when_done, box, list(excluded), retry)

        if self.sync:
            work()
            finish()
            return
        try:
            self.start_thread(work, finish)
        except RuntimeError:
            r.log.exception("起動のスレッドを作れませんでした")
            box["err"] = RuntimeError("PC の資源が足りません。")
            box["hint"] = f"ほかのアプリを閉じてから、{retry}"
            box["friendly"] = True
            finish()

    def finish_restore(
        self,
        rows: list[Row],
        close_when_done: bool,
        box: dict,
        excluded: list[str] = (),
        retry: str | None = None,
    ) -> None:
        """起動が終わったら、結果を画面へ反映する（鍵を持った入口から呼ぶ・中で鍵は取らない）。"""
        self.busy = False
        for x in rows:
            self.row_taken.pop(x.rec["session_id"], None)
        if "err" in box:
            if retry is None:
                retry = self.retry_phrase(rows, close_when_done)
            reselected = False
            if not close_when_done and len(rows) == 1:
                sid1 = rows[0].rec["session_id"]
                before = self.selected
                if (
                    not self.exists(sid1)
                    and sid1 in self.rows
                    and not self.rows[sid1].is_last
                ):
                    self.show_ended = True
                    self.render_tree(sid1)
                    self.render_header()
                if self.exists(sid1):
                    if self.selected != sid1:
                        self.selected = sid1
                    reselected = before != sid1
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
            self.on_select()
            if self.hidden_busy:
                self.show_again()
            self.show_error(
                (
                    f"開けませんでした：{friendly_text}"
                    if box.get("friendly")
                    else "開けませんでした：想定外のエラーです。\n"
                    + moved
                    + f"少し待って、{retry}\n"
                    "同じエラーが続くときは「再読み込み」を押してから試し、それでも"
                    "続くときは下に書いた場所のログを見てください。"
                    "\n\n（エラーの内容："
                    + (
                        f"{type(box['err']).__name__}: {box['err']}"
                        if str(box["err"])
                        else type(box["err"]).__name__
                    )
                    + "）"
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
                row.failed = why
        self.render_header()
        self.opened_sids |= set(res.launched) | set(res.pending)
        for sid in res.launched + res.pending:
            row = self.rows.get(sid)
            if row:
                row.opened_web = sid in res.web_ids
        for sid in res.launched + res.pending:
            row = self.rows.get(sid)
            if row:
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
        failed = len(rows) - len(res.launched) - len(res.skipped) - len(res.pending)
        all_opened = len(res.launched) == len(rows)
        if all_opened and not res.hidden and res.web_fallback:
            msg = res.message + "\n確認したら「閉じる」を押してください。"
            color = COLOR_NOTE
        elif all_opened and not res.hidden:
            msg, color = res.message, COLOR_OK
        elif all_opened:
            msg = res.message + "\n確認したら「閉じる」を押してください。"
            color = COLOR_OK
        elif failed and (res.launched or res.skipped or res.pending):
            msg, color = res.message, COLOR_NOTE
        elif failed:
            msg, color = res.message, COLOR_NG
        else:
            msg = res.message
            if res.skipped:
                msg += "\nすでに動いているものはそのままで問題ありません。"
            msg += "\n確認したら「閉じる」を押してください。"
            color = COLOR_SUB
        if excluded:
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
        self.on_select()
        if self.hidden_busy:
            # 起動中に閉じられていた。知らせることが無ければそのまま終わる
            if not failed and not res.pending and not excluded and not res.web_fallback:
                self.destroy()
                return
            self.show_again()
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
            # 全件を Windows Terminal で開けたときだけ、結果が見えるよう少し待ってから閉じる
            self.close_at = self.clock() + CLOSE_DELAY_SEC

    def show_again(self) -> None:
        """隠していた窓を出し直す（少しだけ手前に。前面に出ることには頼らない・K8）。"""
        self.hidden_busy = False
        self.effect("show")
        self.effect("on_top", True)
        # 手前を外す時刻は、Api が実際に窓を出した後に決める（untop_at）

    def report_apply_failure(self) -> None:
        """起動の結果を画面へ反映できなかった（中の例外）。起動中・隠れたままにせず知らせる。"""
        self.busy = False
        text = "結果を反映できませんでした。ログを見てください。"
        self.set_result(f"{text}\n{r.LOG_PATH}", COLOR_NG)
        if self.hidden_busy:
            self.show_again()
        self.show_error(f"{text}\n\nログの場所：\n{r.LOG_PATH}")

    def start_daemon(self) -> None:
        if self.busy:
            return
        popen = self.popen or subprocess.Popen
        try:
            popen(
                [r.pythonw_exe(), os.path.join(r.HERE, "resumer.py"), "daemon"],
                close_fds=True,
            )
        except OSError as e:
            self.status_text = f"● 記録を始められませんでした：{e}"
            self.status_color = COLOR_NG
            return
        self.status_text = "● 記録を始めています…"
        self.status_color = COLOR_SUB
        self.daemon_check_at = self.clock() + DAEMON_CHECK_SEC

    def check_daemon_started(self) -> None:
        self.reload()
        if not self.ov.daemon_ok:
            self.status_text = f"● 記録を始められませんでした（ログ: {r.LOG_PATH}）"
            self.status_color = COLOR_NG

    def close(self) -> None:
        """「閉じる」・Esc。起動の途中なら隠して待つ（tkinter 版の close と同じ）。"""
        self.cancel_auto(quiet=True)
        self.stop_ended_read()
        if self.busy:
            self.hide_busy()
            self.effect("hide")
            return
        self.destroy()

    def hide_busy(self) -> None:
        """起動の途中で閉じられた。旗を立て、多重起動防止を先に外す（隠すのは呼び出し側）。"""
        self.hidden_busy = True
        if self.lock is not None:
            r.release_instance(self.lock)
            self.lock = None

    def on_window_closing(self) -> bool:
        """× で閉じられようとしている。閉じてよければ True（判断は busy で行う・K5）。

        窓のスレッドから呼ばれるので、窓を動かす頼みは積まない（呼び出し側が hide する）。
        """
        self.cancel_auto(quiet=True)
        self.stop_ended_read()  # 読んでいる途中でも閉じる（読むのはやめる）
        # 積んだ on_top の頼みは捨てる（窓のスレッドの中では窓を動かさない・K3）
        self.effects.clear()
        if self.busy:
            self.hide_busy()
            return False
        self.closed = True
        self.close_at = None
        return True

    # ---- 詳細表示 --------------------------------------------------------

    def show_detail(self, row: Row | None) -> None:
        out: list[list] = []

        def put(text: str, *tags: str) -> None:
            out.append([text, list(tags)])

        self.detail_title = "選択中の行"
        if row is not None:
            info = row.info
            args = row.args or r.resume_args(row.rec, info, self.names_in_use())
            name = r.tab_title(row.rec, info)
            self.detail_title = f"選択中の行：{name}"
            if row.problem:
                put(f"復元できません：{row.problem}\n\n", "key", "warn")
            elif row.failed:
                put(
                    f"直前の復元で開けませんでした：{row.failed}\n"
                    "（チェックは残してあります。もう一度押すと開き直します）\n\n",
                    "key",
                    "warn",
                )
            put(
                f"{where_long(row.rec, args, row.opened_web)} ― {permission_text(args)} ― "
                f"{row.rec.get('cwd', '')}\n",
                "key",
            )
            if row.done == ST_PENDING:
                put(
                    f"… {ST_PENDING}（時間内に起動を確認できませんでした。遅れて起動している"
                    "ことがあるので、2分ほど待ってから「再読み込み」で確かめてください）\n\n"
                )
            elif row.done:
                put(f"✓ {row.done}\n\n")
            elif not row.restorable:
                put("－ 開けません\n\n")
            elif row.checked:
                n = len(self.checked_rows())
                put(
                    f"☑ チェック済み（右下の「チェックした {n} 件を復元」で開きます）\n\n"
                )
            else:
                put(
                    "☐ チェックなし（このままでは復元されません。"
                    "左下のボタンで1件だけ開けます）\n\n"
                )
            sid = row.rec["session_id"]
            if row.name_running and row.restorable:
                if sid in self.ack_same:
                    why = "（知ったうえでチェックを付けています）。"
                elif sid in self.excluded_sids:
                    why = "（復元のときに、開かずにチェックを外しました）。"
                elif row.checked:
                    why = (
                        "（この一覧を読み込んだあとで動き出しました。"
                        "復元を押すと、開くかどうか確かめます）。"
                    )
                elif sid in self.unchecked_at_reload:
                    why = "（一覧を読み込み直したときに、チェックを外しました）。"
                elif (
                    sid not in self.touched and sid in self.same_at_load and row.is_last
                ):
                    why = "（そのため最初はチェックを外してあります）。"
                else:
                    why = "（チェックは付いていません）。"
                put(
                    f"『{row.rec.get('name')}』という名前のセッションがすでに動いています。"
                    "同じ作業を二重に動かしていないか確かめてください"
                    + why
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
                put(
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
                put(
                    "画面には何も出ません。再開したあとは claude.ai のセッション一覧から"
                    "操作できます。"
                    + (
                        "連携アプリの管理に戻すので、連携アプリから操作（/clear など）できます。"
                        if r.companion_managed(row.rec)
                        else ""
                    )
                    + "\n\n"
                )
            put("最後の依頼：\n", "key")
            put(head(info.last_user) + "\n\n")
            put("最後の返答（結び）：\n", "key")
            put(tail(info.last_assistant) + "\n\n")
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
                put(f"{k}：", "key")
                put(f"{v}\n")
        self.detail = out

    def show_sep_hint(self, sep: str) -> None:
        if sep == SEP_LAST:
            self.detail_title = "前回の終了時に稼働"
            text = (
                "起動中は付け外しできません。起動が終わると、" if self.busy else ""
            ) + (
                "左端の印をクリックするか、スペースキーで、前回分のチェックをまとめて"
                "付け外しできます（1件でも付いていれば全部外し、無ければ付けます）。\n"
            )
        else:
            self.detail_title = "以前に終了したもの"
            text = (
                "起動中は切り替えられません。起動が終わると、" if self.busy else ""
            ) + ("スペースキーかクリックで、前回より前に閉じたもの" f"（過去 {r.HISTORY_DAYS} 日）を表示・非表示にできます。\n")
        self.detail = [[text, []]]

    # ---- 表示（JS へ渡すもの） ----------------------------------------------

    def view(self) -> dict:
        """画面に出すものひとそろい（JSON にできる値だけ）。状態は変えない。"""
        rows = []
        for iid in self.visible:
            if iid == SEP_LAST:
                rows.append(
                    {"id": iid, "sep": True, "cells": list(self.last_sep_values())}
                )
            elif iid == SEP_ENDED:
                rows.append(
                    {"id": iid, "sep": True, "cells": list(self.ended_sep_values())}
                )
            else:
                row = self.rows[iid]
                rows.append(
                    {
                        "id": iid,
                        "sep": False,
                        "cells": list(self.values(row)),
                        "cls": self.row_class(row),
                    }
                )
        return {
            "title": r.APP_TITLE,
            "log_path": r.LOG_PATH,  # 画面の処理の失敗を知らせる文に書く
            "startup": self.startup,
            "busy": self.busy,
            "auto": self.auto_view(),
            "header": self.headline(),
            "status": {
                "text": self.status_text,
                "cls": COLOR_CLASS.get(self.status_color, "sub"),
            },
            "subheader": self.subheader(),
            "has_rows": bool(self.rows),
            "empty": "" if self.rows else self.empty_text(),
            "rows": rows,
            "selected": self.selected,
            "detail_title": self.detail_title,
            "detail": self.detail if self.rows else [],
            "result": {
                "text": self.result_text,
                "cls": COLOR_CLASS.get(self.result_color, "sub"),
            },
            "buttons": self.buttons(),
        }


def _start_reader(run) -> threading.Thread:
    """過去分の会話ログを読むスレッド（読むだけなので daemon。閉じるのを待たせない）。"""
    t = threading.Thread(target=run, daemon=True, name="resumer-read")
    t.start()
    return t


def _start_worker(work, finish) -> threading.Thread:
    """起動のスレッドを作る（daemon にしない＝閉じても最後まで走らせる）。

    finish は work の後に同じスレッドで呼ぶ（Api が差し替えて、鍵を取って結果を反映する）。
    """

    def run():
        work()
        finish()

    t = threading.Thread(target=run, daemon=False, name="resumer-launch")
    t.start()
    return t


# ---------------------------------------------------------------------------
# JS からの口
# ---------------------------------------------------------------------------


def _logged(fn):
    """js_api のメソッドの包み。例外はログへ書き、JS には失敗の印を返す（stderr へ出さない）。"""

    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        try:
            return fn(self, *args, **kwargs)
        except Exception:
            r.log.exception("画面の処理で例外が起きました（%s）", fn.__name__)
            return {"error": "画面の処理で例外が起きました。ログを見てください。"}

    return wrapper


class Api:
    """JS（ui/app.js）から呼ばれる口。

    公開の属性（頭に _ の無いもの）は JS へ見せる対象としてたどられる（K9）ので、
    公開してよいのはメソッドだけ。窓・状態・鍵は _ を付けて持つ。
    各メソッドは鍵を取って Controller を動かし、鍵を外してから窓を動かす頼みを実行する。
    """

    def __init__(self, ctl: Controller):
        self._ctl = ctl
        self._lock = threading.Lock()
        self._window = None
        self._destroying = False  # 自分で destroy を頼んだ（closing はそのまま通す）
        self._threads: list[threading.Thread] = []
        # 起動の作業（work と結果の反映）が終わった印。閉じた後はこれだけを時限つきで待つ
        self._work_done: list[threading.Event] = []
        self._last_auto: str | None = None
        # 表示の通し番号（鍵の中で振る）。js_api は並んで走るので、戻りが届く順は
        # 作った順と限らない。JS は描いた番号より古いものを捨てる
        self._seq = 0
        # 頁が page_ready を呼ぶまでは、裏から画面へ押し出さない（受け口がまだ無い）
        self._ready = False
        # 窓の操作（書き換え・隠す・出す・閉じる・手前）は1本の順番待ちの daemon スレッドで
        # 頼んだ順に行う（JS のスレッドの hide と裏の show が逆転しないように。evaluate_js が
        # 返らなくなっても、daemon なのでプロセスの終わりを止めない）
        self._ops: queue.Queue = queue.Queue()
        self._ops_thread: threading.Thread | None = None
        self._ops_inline = False  # 試験用: 順番待ちを使わず、その場で行う
        ctl.start_thread = self._start_thread

    # ---- 中の手続き（鍵を持ったまま呼ぶもの・鍵の外で呼ぶもの） --------------

    def _next_seq(self) -> int:
        """鍵を持ったまま呼ぶ。"""
        self._seq += 1
        return self._seq

    def _take(self) -> tuple[dict, list[dict], list[tuple]]:
        """鍵を持ったまま、表示・問い・頼みを取り出す（payload の json 化も鍵の中で）。

        問いは、開いている問い（pending）を毎回まとめて渡す。一度渡し損ねても（押し出しの
        失敗・JS の描画の例外）次の表示で届き、窓の数が戻らないまま固まらない。
        JS は id で重複を除いて出す。
        """
        ctl = self._ctl
        # 頼みと問いは先に取り出す（表示を組むのに失敗しても、窓の操作は必ず行う）
        effects = list(ctl.effects)
        ctl.effects.clear()
        asks = [q for _cont, q in ctl.pending.values()]
        ctl.outbox.clear()
        try:
            view = ctl.view()
        except Exception:
            r.log.exception("画面の表示を組めませんでした")
            return None, asks, effects
        auto = view.get("auto")
        self._last_auto = auto["time"] if auto else None
        return view, asks, effects

    # ---- 窓の操作の順番待ち --------------------------------------------------

    def _enqueue(self, op: tuple) -> None:
        """窓の操作を順番待ちに積む（鍵の外で呼ぶこと）。"""
        if op[0] == "destroy":
            self._destroying = True  # closing をそのまま通すため、頼んだ時点で立てる
        if self._ops_inline:
            self._do(op)
            return
        if self._ops_thread is None:
            try:
                t = threading.Thread(
                    target=self._ops_loop, daemon=True, name="resumer-ops"
                )
                t.start()
            except RuntimeError:
                # スレッドを作れない。その場で行う（隠れたまま残すよりよい）
                r.log.exception("窓の操作のスレッドを作れませんでした")
                self._do(op)
                return
            self._ops_thread = t
        self._ops.put(op)

    def _ops_loop(self) -> None:
        while True:
            op = self._ops.get()
            try:
                self._do(op)
            except Exception:
                r.log.exception("窓の操作（%s）で例外が起きました", op[0])

    def _drain(self, timeout: float = 5.0) -> bool:
        """順番待ちに積んだ操作が終わるのを待つ（試験用）。"""
        if self._ops_inline or self._ops_thread is None:
            return True
        ev = threading.Event()
        self._ops.put(("mark", ev))
        return ev.wait(timeout)

    def _do(self, op: tuple) -> None:
        """窓の操作を1つ行う（順番待ちのスレッド、または試験ではその場で）。"""
        kind = op[0]
        if kind == "mark":
            op[1].set()
            return
        win = self._window
        if win is None:
            return
        if kind == "eval":
            if not self._destroying:
                self._eval(op[1])
            return
        try:
            if kind == "destroy":
                win.destroy()
            elif kind == "hide":
                win.hide()
            elif kind == "show":
                win.show()
                # 少しだけ手前に置く時間は、実際に出した後から数える
                with self._lock:
                    self._ctl.untop_at = self._ctl.clock() + MANUAL_TOP_SEC
            elif kind == "on_top":
                set_topmost(win, bool(op[1]))
        except Exception:
            r.log.exception("窓の操作（%s）に失敗しました", kind)

    def _out(self, effects: list[tuple], script: str | None) -> None:
        """窓の操作と画面の書き換えを順番待ちに積む。

        窓を出し直すときは、出してから書き換える（隠れた窓は書き換えが届かないことがある）。
        閉じるときは書き換えない。
        """
        kinds = {e[0] for e in effects}
        if "destroy" in kinds:
            script = None
        if "show" in kinds:
            for e in effects:
                self._enqueue(e)
            if script:
                self._enqueue(("eval", script))
            return
        if script:
            self._enqueue(("eval", script))
        for e in effects:
            self._enqueue(e)

    def _run_effects(self, effects: list[tuple]) -> None:
        """窓を動かす頼みを順番待ちに積む（鍵の外で呼ぶこと）。"""
        self._out(effects, None)

    def _call(self, fn, guarded: bool = True) -> dict:
        """JS からの呼び出しの共通の形: 鍵の中で fn(ctl)、鍵の外で窓を動かす。

        guarded: 確認の窓・エラーの窓が出ている間（modal）は受け付けない操作か
        （受け付けるのは答え・閉じる・頁の準備・表示の取り直しだけ）。
        fn が例外を投げても、積まれた窓の操作と開いている問いは渡す。
        """
        error = None
        with self._lock:
            if not (guarded and self._ctl.modal):
                try:
                    fn(self._ctl)
                except Exception:
                    r.log.exception("画面の処理で例外が起きました")
                    error = "画面の処理で例外が起きました。ログを見てください。"
            view, asks, effects = self._take()
            payload = {"seq": self._next_seq(), "view": view, "asks": asks}
            if error:
                payload["error"] = error
            # 鍵の中で json にして、鍵の外で読み途中に書き換わらないようにする
            try:
                text = json.dumps(payload, ensure_ascii=False)
            except Exception:
                r.log.exception("画面へ渡す表示を json にできませんでした")
                text = json.dumps(
                    {"seq": payload["seq"], "error": "表示を作れませんでした。"}
                )
        self._run_effects(effects)
        return json.loads(text)

    def _push(self, fn) -> None:
        """裏（刻み・起動のスレッド）からの入口: 鍵の中で fn(ctl)、鍵の外で画面へ押し出す。

        残り時間の秒が動いただけなら、帯（auto）だけを送る（一覧を毎秒作り直さない）。
        画面の書き換え（evaluate_js）は順番待ちの daemon スレッドが行う。evaluate_js は窓が
        閉じるのと重なると時限なしで返らないことがあり、daemon でない起動のスレッドが
        そこで止まると、プロセスが終われなくなるため。
        表示を組む・json にするのに失敗しても、積まれた窓の操作（出し直す・閉じる）は行う。
        """
        script = None
        with self._lock:
            ctl = self._ctl
            try:
                changed = fn(ctl)
            except Exception:
                r.log.exception("裏の処理で例外が起きました")
                changed = True
            if not (changed or ctl.outbox or ctl.effects):
                try:
                    auto = ctl.auto_view()
                except Exception:
                    r.log.exception("残り時間の表示を組めませんでした")
                    return
                now = auto["time"] if auto else None
                if now == self._last_auto:
                    return
                self._last_auto = now
                payload = {"seq": self._next_seq(), "auto": auto}
                effects: list[tuple] = []
            else:
                view, asks, effects = self._take()
                payload = {"seq": self._next_seq(), "asks": asks}
                if view is not None:
                    payload["view"] = view
            # 頁の受け口ができる前は書き換えない（問いは page_ready の戻りで届く）
            if self._ready:
                try:
                    # ensure_ascii（既定）で、JS の式に埋めても行の区切り文字等で壊れない
                    text = json.dumps(payload)
                    script = f"window.resumerPush && window.resumerPush({text})"
                except Exception:
                    r.log.exception("画面へ押し出す表示を json にできませんでした")
        self._out(effects, script)

    def _eval(self, script: str) -> None:
        win = self._window
        if win is None or self._destroying:
            return
        try:
            win.evaluate_js(script)
        except Exception:
            r.log.exception("画面の書き換えに失敗しました")

    def _start_thread(self, work, finish) -> None:
        """起動のスレッド（daemon にしない）。終わったら鍵を取って結果を反映し、押し出す。"""
        finished = threading.Event()

        def apply(c):
            try:
                finish()
            except Exception:
                # 結果の反映で落ちても、起動中のまま・隠れたままにしない
                r.log.exception("起動の結果を画面へ反映できませんでした")
                c.report_apply_failure()
            return True

        def done():
            try:
                self._push(apply)
            finally:
                finished.set()

        try:
            t = _start_worker(work, done)
        except BaseException:
            # スレッドを作れなかった。待つ印は立てて積まない（閉じた後に待ち続けない）
            finished.set()
            raise
        self._work_done.append(finished)
        self._threads.append(t)

    def _tick(self) -> None:
        """刻みのスレッドから呼ぶ。"""
        self._push(lambda c: c.tick())

    def _on_closing(self) -> bool:
        """× で閉じるとき（窓のスレッドで呼ばれる）。evaluate_js は呼ばない（K3）。"""
        if self._destroying:
            return True
        if not self._lock.acquire(timeout=CLOSING_LOCK_SEC):
            r.log.warning("閉じる手続きが鍵を取れなかったので、閉じるのをやめました")
            return False
        try:
            ok = self._ctl.on_window_closing()
        finally:
            self._lock.release()
        if not ok:
            # 起動の途中。隠して待つ（closing の中の hide はすぐ戻る・K5）
            try:
                self._window.hide()
            except Exception:
                r.log.exception("窓を隠せませんでした")
        return ok

    def _join(self, timeout: float | None = None) -> bool:
        """起動の作業（work と結果の反映）が終わるのを、時限つきで待つ。終われば True。

        スレッドの join ではなく作業の終わりの印を待つ（画面の書き換えは順番待ちの
        daemon スレッドに投げているので、作業の終わりは窓の状態に左右されない）。
        時限が過ぎても run_gui は戻るが、起動のスレッドは daemon でないので、
        プロセスは起動が終わるまで残る（Python が終わりにそのスレッドを待つ）。
        """
        timeout = JOIN_TIMEOUT_SEC if timeout is None else timeout
        deadline = time.monotonic() + timeout
        ok = True
        for ev in list(self._work_done):
            if not ev.wait(max(0.0, deadline - time.monotonic())):
                ok = False
        if not ok:
            r.log.warning(
                "起動の作業が %d 秒たっても終わりませんでした（画面は閉じました。"
                "プロセスは起動が終わるまで残ります）",
                timeout,
            )
        return ok

    # ---- JS へ見せるメソッド -------------------------------------------------

    @_logged
    def page_ready(self):
        """頁を開いた（開き直した）。残っている問いを取り消し、数を 0 に戻す。"""
        out = self._call(lambda c: c.page_ready(), guarded=False)
        self._ready = True
        return out

    @_logged
    def get_view(self):
        return self._call(lambda c: None, guarded=False)

    @_logged
    def answer(self, qid, choice):
        return self._call(lambda c: c.answer(int(qid), choice), guarded=False)

    @_logged
    def select(self, iid):
        return self._call(lambda c: c.select(iid))

    @_logged
    def move(self, step, page=10):
        """選ぶ行を相対で動かす（step: 数・"home"・"end"・"page_down"・"page_up"）。"""
        return self._call(lambda c: c.move(step, int(page)))

    @_logged
    def click(self, iid, on_check):
        return self._call(lambda c: c.on_click(iid, bool(on_check)))

    @_logged
    def double(self, iid, on_check):
        return self._call(lambda c: c.on_double(iid, bool(on_check)))

    @_logged
    def key(self, name):
        def go(c):
            if name == "space":
                c.on_space()
            elif name == "enter":
                c.on_return()
            elif name == "escape":
                c.on_escape()

        return self._call(go)

    @_logged
    def select_last(self):
        return self._call(lambda c: c.select_last())

    @_logged
    def select_none(self):
        return self._call(lambda c: c.select_none())

    @_logged
    def reload(self):
        return self._call(lambda c: c.reload())

    @_logged
    def restore_checked(self):
        return self._call(lambda c: c.restore_checked())

    @_logged
    def restore_selected(self):
        return self._call(lambda c: c.restore_selected())

    @_logged
    def start_daemon(self):
        return self._call(lambda c: c.start_daemon())

    @_logged
    def cancel_auto(self):
        return self._call(lambda c: c.cancel_auto())

    @_logged
    def close(self):
        return self._call(lambda c: c.close(), guarded=False)


# ---------------------------------------------------------------------------
# 窓の外まわり（作業領域・例外の受け口・起動）
# ---------------------------------------------------------------------------


class _Rect(ctypes.Structure):
    _fields_ = [(n, ctypes.c_long) for n in ("left", "top", "right", "bottom")]


def work_area() -> tuple[int, int, int, int] | None:
    """作業領域（タスクバーを除く）の左端・上端・高さ・幅を、pywebview の座標（論理）で返す。

    SPI_GETWORKAREA は、DPI を意識するプロセスでは物理の値、意識しないプロセスでは
    拡大率で割った値を返す。pywebview の x・y・width・height は論理の値（K7）なので、
    物理なら拡大率で割る。窓の高さは枠を含む外形（K7）なので、枠は引かない。
    取れなければ None。
    """
    try:
        user32 = ctypes.windll.user32
        rect = _Rect()
        if not user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
            return None
        scale = 1.0
        try:
            ctx = user32.GetThreadDpiAwarenessContext()
            aware = user32.GetAwarenessFromDpiAwarenessContext(ctx)
            if aware:  # 0 = 意識しない（値はもう論理）
                scale = user32.GetDpiForSystem() / 96.0
        except (AttributeError, OSError):
            scale = 1.0
        scale = scale if scale > 0 else 1.0
        return (
            int(rect.left / scale),
            int(rect.top / scale),
            int((rect.bottom - rect.top) / scale),
            int((rect.right - rect.left) / scale),
        )
    except (AttributeError, OSError):
        return None


def window_geometry(area: tuple[int, ...] | None) -> dict:
    """窓の位置と大きさ（論理の値）。tkinter 版と同じく作業領域の上端・左から 40 に置く。

    area: work_area() の (左端, 上端, 高さ, 幅)。幅は作業領域の幅から 80 を引いた幅を
    上限にする（狭い画面で右端がはみ出さないように。最小の幅 780 は窓の側が守る）。
    """
    width = 1120
    if area:
        left, top, usable = area[:3]
        if len(area) > 3 and area[3] > 0:
            width = max(780, min(width, area[3] - 80))
        height = min(760, max(480, usable))
        return {"x": left + 40, "y": top, "width": width, "height": height}
    return {"width": width, "height": 760}


def attach_logging() -> None:
    """例外の3つの受け口をログへ向ける（stderr へ出さない・K6）。

    pywebview は import のときに自分の stderr への出し先を付けるが、既に出し先が
    あれば付けない。そのため ``import webview`` より前に呼ぶこと。
    """
    pv = logging.getLogger("pywebview")
    for h in r.log.handlers:
        if h not in pv.handlers:
            pv.addHandler(h)
    if not pv.handlers:
        pv.addHandler(logging.NullHandler())
    pv.propagate = False

    def hook(args):
        if args.exc_type is SystemExit:
            return
        r.log.error(
            "画面のスレッド（%s）で例外が起きました",
            getattr(args.thread, "name", "?"),
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    threading.excepthook = hook


class _Ticker:
    """刻みのスレッド（自動の復元・遅らせた処理）。窓が隠れても Python の側で進む。"""

    def __init__(self, api: Api, interval: float = TICK_SEC):
        self._api = api
        self._interval = interval
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="resumer-tick"
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self._api._tick()
            except Exception:
                r.log.exception("刻みの処理で例外が起きました")


def run_gui(startup: bool = False) -> int:
    """復元画面を開く。中で例外が起きたらログに残し、r.GUI_FAILED_CODE で終わる。"""
    try:
        return _run_gui(startup)
    except Exception:
        r.log.exception("復元画面が途中で失敗しました")
        return r.GUI_FAILED_CODE


def _import_webview():
    """pywebview を読む（受け口をログへ向けてから。K6）。"""
    attach_logging()
    import webview  # noqa: PLC0415

    return webview


def _run_gui(startup: bool, webview_mod=None) -> int:
    lock = r.single_instance("gui")
    if lock is None:
        return 0  # 既に開いている
    held = {"ctl": None}
    try:
        return _run_window(startup, lock, held, webview_mod)
    except BaseException:
        # 途中の例外でも多重起動の印は外す（予備の tkinter 版が「既に開いている」で
        # 黙って終わらないように）。正常の経路では start() の後で外している
        ctl = held["ctl"]
        if ctl is None:
            r.release_instance(lock)
        elif ctl.lock is not None:
            r.release_instance(ctl.lock)
            ctl.lock = None
        raise


def _run_window(startup: bool, lock, held: dict, webview_mod=None) -> int:
    if startup:
        if not any(c.checked for c in r.gather_candidates().candidates):
            return 0  # 出すものが無ければ黙って終わる
    webview = webview_mod or _import_webview()
    ctl = Controller(startup)
    ctl.lock = lock
    held["ctl"] = ctl
    api = Api(ctl)
    geo = window_geometry(work_area())
    win = webview.create_window(
        r.APP_TITLE,
        UI_INDEX,
        js_api=api,
        min_size=(780, 480),
        on_top=True,  # ログオン時は常に手前。手で開いたときは loaded の後 1.5 秒で外す
        **geo,
    )
    api._window = win
    state = {"failed": False}
    loaded = threading.Event()

    def on_closing():
        return api._on_closing()

    def on_loaded():
        if loaded.is_set():
            return  # 頁の読み直し（page_ready が JS から来る）
        loaded.set()
        renderer = getattr(getattr(win, "gui", None), "renderer", None) or getattr(
            webview, "renderer", None
        )
        if renderer != "edgechromium":
            # K1: ランタイムが無いと例外にならず MSHTML で黙って動く
            r.log.error(
                "復元画面を WebView2 で開けませんでした（描画: %s）。"
                "WebView2 ランタイムを確かめてください",
                renderer,
            )
            fail_and_close()
            return
        if not startup:
            with api._lock:
                ctl.untop_at = ctl.clock() + MANUAL_TOP_SEC

    def fail_and_close():
        state["failed"] = True
        api._destroying = True
        # destroy しても start() が戻らない（WebView2 を作れなかった窓等）ときは、ログを
        # 書き切ってからプロセスを終える（常駐が終了コードで出し直しを決めるため）。
        # destroy 自体が固まることもある（shown を待つ）ので、時限は先に仕掛ける
        t = threading.Timer(DESTROY_GRACE_SEC, lambda: _hard_exit(startup, ctl))
        t.daemon = True
        state["timer"] = t
        t.start()
        try:
            win.destroy()
        except Exception:
            r.log.exception("失敗した画面を閉じられませんでした")

    def watchdog():
        if not loaded.wait(LOADED_TIMEOUT_SEC):
            r.log.error(
                "復元画面の頁が %d 秒たっても読み込まれませんでした（WebView2 を作れない"
                "画面のないセッション等）",
                LOADED_TIMEOUT_SEC,
            )
            fail_and_close()

    win.events.closing += on_closing
    win.events.loaded += on_loaded
    threading.Thread(target=watchdog, daemon=True, name="resumer-watchdog").start()
    ticker = _Ticker(api)
    ticker.start()
    try:
        webview.start(gui="edgechromium", debug=False)
    finally:
        ticker.stop()
        # start() が戻った（窓は閉じた）。強制終了の時限は要らない
        if state.get("timer") is not None:
            state["timer"].cancel()
        # 多重起動の印は先に外す（起動の作業を待つ間に、もう一度開けるように）
        if ctl.lock is not None:
            r.release_instance(ctl.lock)
            ctl.lock = None
        # 起動のスレッドは daemon ではない。結果（後片付け・記録）を書き終えるまで待つ
        api._join()
    return r.GUI_FAILED_CODE if state["failed"] else 0


def _hard_exit(startup: bool = True, ctl=None) -> None:
    r.log.error("画面が閉じられないので、プロセスを終えます")
    try:
        if not startup:
            # 手で開いた画面。main まで戻らないので、予備の tkinter 版はここで起こす
            # （ログオン時は常駐が終了コードを見て出し直す）。印を先に外す
            if ctl is not None and ctl.lock is not None:
                r.release_instance(ctl.lock)
                ctl.lock = None
            r.relaunch_tk_gui()
    except Exception:
        r.log.exception("予備の画面を起こせませんでした")
    finally:
        # 番犬の役目は必ず終えること。予備の失敗でも止めない
        logging.shutdown()
        os._exit(r.GUI_FAILED_CODE)
