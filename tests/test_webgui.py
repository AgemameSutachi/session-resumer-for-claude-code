"""pywebview 版の復元画面（resumer_webgui）の単体試験。窓は開かない。

本物の記録・会話ログ・連携アプリの設定・動いているセッションは読まない
（resumer の読み出しの関数を偽のものに差し替える）。起動も差し替える。
"""

from __future__ import annotations

import ctypes
import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 本物の常駐の設定（config.json）は読まない（作らない無いパスへ向ける）
os.environ["CLAUDE_RESUMER_CONFIG"] = os.path.join(
    tempfile.gettempdir(), "claude-resumer-test-no-config", "config.json"
)

import resumer as r  # noqa: E402
import resumer_webgui as w  # noqa: E402


class FakeClock:
    """差し替えの時計（monotonic の代わり）。"""

    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


class Base(unittest.TestCase):
    """偽の記録で Controller を作るための土台。"""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.cands: list[r.Candidate] = []
        self.running_names: set[str] = set()
        self.live: list = []  # 押した時点で動いているもの（SimpleNamespace）
        self.live_error = False
        self.launched: list = []
        self.launch_result = None
        self.launch_error: Exception | None = None
        self.released = []
        patches = [
            mock.patch.object(r, "USE_COMPANION_RESUME", False),
            mock.patch.object(r, "gather_candidates", self.fake_gather),
            mock.patch.object(r, "read_transcript", self.fake_transcript),
            mock.patch.object(r, "record_projects_dir", lambda rec: self.td.name),
            mock.patch.object(r, "recently_launched_names", lambda now: set()),
            mock.patch.object(r, "load_trial_conf", lambda: None),
            mock.patch.object(r, "current_live", self.fake_live),
            mock.patch.object(r, "_launched_entries", lambda now: {}),
            mock.patch.object(r, "release_instance", self.released.append),
            mock.patch.object(
                r,
                "_companion_call",
                mock.Mock(side_effect=AssertionError("連携アプリを呼んではいけない")),
            ),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    # ---- 偽の読み出し ----

    def add(self, sid, name, last=True, checked=True):
        rec = {
            "session_id": sid,
            "name": name,
            "name_source": "user",
            "cwd": self.td.name,
            "win_session": 1,
            "last_seen": 1.0,
        }
        self.cands.append(
            r.Candidate(rec, r.GROUP_LAST if last else r.GROUP_ENDED, checked)
        )
        return rec

    def fake_gather(self, now=None):
        # 本物と同じく、同じ名前が動いているものは最初からチェックを外す
        cands = [r.Candidate(dict(c.record), c.group, c.checked) for c in self.cands]
        r.uncheck_name_running(cands, self.running_names)
        return r.Overview(
            cands, "run-a", 500.0, set(), True, 900.0, "", set(self.running_names)
        )

    def fake_transcript(self, sid, projects_dir):
        return r.TranscriptInfo(
            path=os.path.join(self.td.name, sid + ".jsonl"),
            title="",
            cwd=self.td.name,
            last_user="依頼の本文",
            last_assistant="返答の本文",
            last_time=1.0,
        )

    def fake_live(self, conf):
        if self.live_error:
            raise OSError("試験: 取り直せない")
        return list(self.live)

    def fake_launch(self, items):
        self.launched.append([rec["session_id"] for rec, _ in items])
        if self.launch_error:
            raise self.launch_error
        if self.launch_result is not None:
            return self.launch_result
        ids = [rec["session_id"] for rec, _ in items]
        return r.LaunchResult(f"{len(ids)} 件を開きました。", ids, [])

    def make(self, startup=False, clock=None, start_thread=None, sync=True):
        ctl = w.Controller(
            startup,
            clock=clock or FakeClock(),
            wall=lambda: 2000.0,
            launcher=self.fake_launch,
            start_thread=start_thread,
            popen=mock.Mock(),
        )
        ctl.sync = sync
        return ctl

    @staticmethod
    def checked(ctl):
        return {x.rec["session_id"] for x in ctl.checked_rows()}


class DialogTest(Base):
    """確認の窓（案B）の数・既定・続く問い。"""

    def test_confirm_default_is_cancel_and_answer_restores_count(self):
        self.add("a", "same1")
        self.add("b", "same2")
        self.running_names = {"same1", "same2"}
        ctl = self.make()
        self.assertEqual(self.checked(ctl), set())
        ctl.select_last()
        self.assertEqual(ctl.modal, 1)
        q = ctl.outbox[-1]
        self.assertEqual(q["default"], 1)
        self.assertEqual(q["choices"][1], "やめる")
        self.assertFalse(any("おすすめ" in c for c in q["choices"]))
        ctl.answer(q["id"], None)  # Esc・×
        self.assertEqual(ctl.modal, 0)
        self.assertEqual(self.checked(ctl), set())
        # 二重の答えは無視する（数が負にならない）
        ctl.answer(q["id"], 0)
        self.assertEqual(ctl.modal, 0)

    def test_three_choice_default_zero_with_recommend(self):
        self.add("a", "free")
        self.add("b", "same")
        self.add("c", "free2", checked=False)
        self.running_names = {"same"}
        ctl = self.make()
        ctl.select_none()
        ctl.select_last()
        q = ctl.outbox[-1]
        self.assertEqual(q["default"], 0)
        self.assertTrue(q["choices"][0].endswith("（おすすめ）"))
        self.assertEqual(len(q["choices"]), 3)
        ctl.answer(q["id"], 0)
        self.assertEqual(self.checked(ctl), {"a", "c"})
        self.assertEqual(ctl.modal, 0)

    def test_page_ready_resets_count_but_reload_does_not(self):
        self.add("a", "same")
        self.running_names = {"same"}
        ctl = self.make()
        ctl.select_last()
        self.assertEqual(ctl.modal, 1)
        ctl.reload()
        self.assertEqual(ctl.modal, 1)
        self.assertEqual(len(ctl.pending), 1)
        ctl.page_ready()
        self.assertEqual(ctl.modal, 0)
        self.assertEqual(ctl.pending, {})

    def test_questions_continue_same_name_then_count(self):
        """同じ名前の3択に答えると、件数の確認が続けて出る（数は1のまま）。"""
        n = w.CONFIRM_OVER + 2
        for i in range(n):
            self.add(f"s{i:02d}", f"name{i:02d}")
        ctl = self.make()
        self.assertEqual(len(self.checked(ctl)), n)
        # 読み込んだあとで1件の名前が動き出した
        self.live = [types.SimpleNamespace(name="name00", session_id="other")]
        ctl.restore_checked()
        q1 = ctl.outbox[-1]
        self.assertEqual(q1["default"], 0)
        self.assertEqual(ctl.modal, 1)
        ctl.answer(q1["id"], 0)  # 同じ名前のもの以外を開く
        self.assertEqual(ctl.modal, 1)
        q2 = ctl.outbox[-1]
        self.assertIsNot(q1, q2)
        self.assertEqual(q2["default"], 1)
        self.assertIn(f"{n - 1} 件を一度に開きます", q2["text"])
        self.assertEqual(self.launched, [])
        ctl.answer(q2["id"], 0)
        self.assertEqual(ctl.modal, 0)
        self.assertEqual(len(self.launched), 1)
        self.assertNotIn("s00", self.launched[0])
        self.assertEqual(len(self.launched[0]), n - 1)
        # 除外した行はチェックを外し、理由を覚える
        self.assertIn("s00", ctl.excluded_sids)
        self.assertIn("s00", ctl.touched)

    def test_restore_selected_same_name_cancel_defers_auto(self):
        self.add("a", "x")
        clock = FakeClock()
        ctl = self.make(startup=True, clock=clock)
        self.assertTrue(ctl.auto_on)
        ctl.select("a")
        self.live = [types.SimpleNamespace(name="x", session_id="other")]
        clock.t += 290  # 残り10秒
        ctl.restore_selected()
        q = ctl.outbox[-1]
        self.assertEqual(q["default"], 1)
        ctl.answer(q["id"], 1)  # やめる
        self.assertGreaterEqual(ctl.auto_deadline, clock.t + 30)
        self.assertNotIn("a", ctl.row_taken)
        self.assertEqual(self.launched, [])

    def test_select_last_cancel_defers_auto(self):
        # 一括チェックの問いを期限の後に取り消しても、直後に自動で押さない
        for ans in (None, 2):  # Esc・× と「やめる」
            with self.subTest(ans=ans):
                self.cands = []
                self.add("a", "free")
                self.add("b", "same")
                self.running_names = {"same"}
                clock = FakeClock()
                ctl = self.make(startup=True, clock=clock)
                self.assertTrue(ctl.auto_on)
                ctl.select_none()
                clock.t += 400  # 押す期限を過ぎた
                ctl.select_last()
                q = ctl.outbox[-1]
                self.assertEqual(len(q["choices"]), 3)
                ctl.answer(q["id"], ans)
                self.assertGreaterEqual(ctl.auto_deadline, clock.t + 30)
                self.assertEqual(self.checked(ctl), set())
                self.assertEqual(self.launched, [])

    def test_select_last_confirm_cancel_defers_auto(self):
        # 2択（同じ名前のもの以外はもう付いている）の取り消しも同じ
        self.add("a", "free")
        self.add("b", "same")
        self.running_names = {"same"}
        clock = FakeClock()
        ctl = self.make(startup=True, clock=clock)
        clock.t += 400
        ctl.select_last()
        q = ctl.outbox[-1]
        self.assertEqual(len(q["choices"]), 2)
        ctl.answer(q["id"], 1)  # やめる
        self.assertGreaterEqual(ctl.auto_deadline, clock.t + 30)
        # 延ばした間は、刻みが来ても押さない（チェック済みの a が残っている）
        ctl.tick_auto()
        self.assertEqual(self.launched, [])
        clock.t += 31
        ctl.tick_auto()
        self.assertEqual(self.launched, [["a"]])

    def test_select_last_chosen_does_not_defer(self):
        # 選んだとき（取り消しでない）は延ばさず、期限が過ぎていれば次の刻みで押す
        self.add("a", "free")
        self.add("b", "same")
        self.running_names = {"same"}
        clock = FakeClock()
        ctl = self.make(startup=True, clock=clock)
        ctl.select_none()
        clock.t += 400
        before = ctl.auto_deadline
        ctl.select_last()
        q = ctl.outbox[-1]
        ctl.answer(q["id"], 0)  # 同じ名前のもの以外にチェック
        self.assertEqual(ctl.auto_deadline, before)
        self.assertEqual(self.checked(ctl), {"a"})
        ctl.tick_auto()
        self.assertEqual(self.launched, [["a"]])

    def test_toggle_last_cancel_defers_auto(self):
        # 区切りの行の印から出る同じ問いの取り消しも延ばす
        self.add("a", "free")
        self.add("b", "same")
        self.running_names = {"same"}
        clock = FakeClock()
        ctl = self.make(startup=True, clock=clock)
        ctl.select_none()
        clock.t += 400
        ctl.toggle_last()
        q = ctl.outbox[-1]
        ctl.answer(q["id"], None)
        self.assertGreaterEqual(ctl.auto_deadline, clock.t + 30)

    def test_error_dialog_counts_and_defers(self):
        self.add("a", "x")
        clock = FakeClock()
        ctl = self.make(startup=True, clock=clock)
        self.launch_error = RuntimeError("試験の失敗")
        ctl.select("a")
        ctl.restore_selected()
        self.assertFalse(ctl.busy)
        q = ctl.outbox[-1]
        self.assertEqual(q["kind"], "error")
        self.assertEqual(ctl.modal, 1)
        self.assertIn("想定外のエラー", ctl.result_text)
        clock.t += 1
        ctl.auto_on = True  # 延ばすのを見るため（restore_selected は自動を止めない）
        ctl.answer(q["id"], 0)
        self.assertEqual(ctl.modal, 0)
        self.assertGreaterEqual(ctl.auto_deadline, clock.t + 30)


class AutoTest(Base):
    """ログオン時の自動の復元（5分・30秒延ばし・やり直し上限）。"""

    def test_countdown_fires_at_deadline(self):
        self.add("a", "x")
        clock = FakeClock()
        ctl = self.make(startup=True, clock=clock)
        self.assertEqual(ctl.auto_view()["time"], "5:00")
        clock.t += 299.5
        self.assertFalse(ctl.tick())
        self.assertEqual(ctl.auto_view()["time"], "0:01")
        self.assertTrue(ctl.auto_view()["urgent"])
        clock.t += 0.5
        self.assertTrue(ctl.tick())
        self.assertEqual(self.launched, [["a"]])
        self.assertFalse(ctl.auto_on)
        self.assertTrue(ctl.result_text.startswith("時間が来たので、自動で"))

    def test_not_fired_while_modal_or_busy(self):
        self.add("a", "x")
        clock = FakeClock()
        ctl = self.make(startup=True, clock=clock)
        ctl.modal = 1
        clock.t += 400
        self.assertFalse(ctl.tick())
        self.assertEqual(self.launched, [])
        ctl.modal = 0
        ctl.busy = True
        self.assertFalse(ctl.tick())
        ctl.busy = False
        self.assertTrue(ctl.tick())
        self.assertEqual(self.launched, [["a"]])

    def test_retry_up_to_max_then_stop(self):
        self.add("a", "x")
        clock = FakeClock()
        ctl = self.make(startup=True, clock=clock)
        self.live_error = True
        clock.t += 300
        for i in range(w.AUTO_RETRY_MAX):
            ctl.effects.clear()
            self.assertTrue(ctl.tick())
            self.assertEqual(ctl.auto_tries, i + 1)
            self.assertTrue(ctl.auto_on)
            self.assertIn(("on_top", True), ctl.effects)
            self.assertIn("もう一度押します", ctl.auto_view()["text"])
            clock.t += w.AUTO_RETRY_SEC
        self.assertTrue(ctl.tick())
        self.assertFalse(ctl.auto_on)
        self.assertEqual(self.launched, [])
        self.assertIn(f"{w.AUTO_RETRY_MAX + 1} 回", ctl.result_text)
        self.assertEqual(ctl.result_color, w.COLOR_NG)

    def test_auto_skips_same_name_without_asking(self):
        self.add("a", "x")
        self.add("b", "y")
        clock = FakeClock()
        ctl = self.make(startup=True, clock=clock)
        self.live = [types.SimpleNamespace(name="x", session_id="other")]
        clock.t += 300
        ctl.tick()
        self.assertEqual(ctl.modal, 0)
        self.assertEqual(self.launched, [["b"]])
        self.assertIn("a", ctl.excluded_sids)

    def test_cancel_auto_writes_result(self):
        self.add("a", "x")
        ctl = self.make(startup=True)
        ctl.cancel_auto()
        self.assertFalse(ctl.auto_on)
        self.assertIn("自動の復元を止めました", ctl.result_text)
        self.assertIn(("on_top", False), ctl.effects)


class CompanionManagedTest(Base):
    """記録の managed を連携アプリの管理として扱うのは、連携アプリが有効なときだけ。"""

    def detail_of(self, sid):
        ctl = self.make()
        ctl.select(sid)
        return ctl, "".join(t for t, _ in ctl.detail)

    def test_disabled_managed_is_terminal_without_companion_text(self):
        """無効なら managed でもタブ（画面（1））で開き、連携アプリの話を出さない。"""
        rec = self.add("a", "x")
        rec["managed"] = True
        ctl, text = self.detail_of("a")
        self.assertEqual(ctl.rows["a"].how, r.HOW_TERMINAL)
        self.assertNotIn("連携アプリ", text)

    def test_enabled_managed_is_hidden_with_companion_text(self):
        """有効なら managed は窓なしで開き、連携アプリの管理に戻すと書く。"""
        rec = self.add("a", "x")
        rec["managed"] = True
        with mock.patch.object(r, "companion_enabled", lambda: True):
            ctl, text = self.detail_of("a")
            self.assertEqual(ctl.rows["a"].how, r.HOW_HIDDEN1)
        self.assertIn("連携アプリの管理に戻す", text)


class StateSetTest(Base):
    """同じ名前が稼働中の状態の集合（tkinter 版と同じ振る舞い）。"""

    def test_reload_keeps_touched_and_unchecks_new_same(self):
        self.add("a", "x")
        self.add("b", "y")
        ctl = self.make()
        ctl.toggle("a")  # 外す（触った）
        self.assertIn("a", ctl.touched)
        self.running_names = {"y"}
        ctl.reload()
        self.assertNotIn("a", self.checked(ctl))  # 触った値を引き継ぐ
        self.assertNotIn("b", self.checked(ctl))  # 動き出したので外して知らせる
        self.assertIn("b", ctl.unchecked_at_reload)
        self.assertIn("動き出したためチェックを外しました", ctl.result_text)
        ctl.select("b")
        text = "".join(t for t, _ in ctl.detail)
        self.assertIn("一覧を読み込み直したときに", text)

    def test_ack_same_when_checked_knowingly(self):
        self.add("a", "x")
        self.running_names = {"x"}
        ctl = self.make()
        self.assertIn("a", ctl.same_at_load)
        ctl.select("a")
        self.assertIn("そのため最初は", "".join(t for t, _ in ctl.detail))
        ctl.toggle("a")
        self.assertIn("a", ctl.ack_same)
        ctl.reload()
        self.assertIn("a", self.checked(ctl))  # 知ったうえで付けたので外さない

    def test_opened_names_and_passed_names(self):
        self.add("a", "x")
        self.add("b", "x", last=False, checked=False)
        ctl = self.make()
        ctl.select("a")
        ctl.restore_selected()
        self.assertIn("a", ctl.opened_sids)
        self.assertIn("x", ctl.opened_names)
        self.assertIn("x", ctl.passed_names)
        self.assertEqual(ctl.rows["a"].done, w.ST_DONE)
        # 同じ名前の行は名前なしで開く予定になる
        self.assertTrue(ctl.rows["b"].drops_name)

    def test_sep_rows_and_toggle_ended(self):
        self.add("a", "x")
        self.add("b", "y", last=False, checked=False)
        ctl = self.make()
        self.assertEqual(ctl.visible, [w.SEP_LAST, "a", w.SEP_ENDED])
        ctl.on_click(w.SEP_ENDED, False)
        self.assertEqual(ctl.visible, [w.SEP_LAST, "a", w.SEP_ENDED, "b"])
        v = ctl.view()
        self.assertEqual(v["rows"][0]["cells"][0], w.CHECK_ON)
        ctl.on_click(w.SEP_LAST, True)  # 1件でも付いていれば全部外す
        self.assertEqual(self.checked(ctl), set())
        self.assertEqual(ctl.view()["rows"][0]["cells"][0], w.CHECK_OFF)

    def test_double_click_toggles_back_and_sep_ignored(self):
        self.add("a", "x")
        self.add("b", "y", last=False, checked=False)
        ctl = self.make()
        ctl.on_click("a", True)
        ctl.on_double("a", True)
        self.assertIn("a", self.checked(ctl))  # 2回で元に戻る
        ctl.on_click("a", False)
        ctl.on_double("a", False)
        self.assertIn("a", self.checked(ctl))  # 印の外では変わらない
        ctl.on_click(w.SEP_ENDED, False)
        ctl.on_double(w.SEP_ENDED, False)
        self.assertTrue(ctl.show_ended)  # 2回目で閉じ戻さない

    def test_enter_on_sep_acts_like_space(self):
        self.add("a", "x")
        ctl = self.make()
        ctl.select(w.SEP_LAST)
        ctl.on_return()
        self.assertEqual(self.checked(ctl), set())
        self.assertEqual(self.launched, [])
        ctl.select("a")
        ctl.on_space()
        ctl.on_return()
        self.assertEqual(self.launched, [["a"]])

    def test_escape_only_closes_manual(self):
        self.add("a", "x")
        ctl = self.make(startup=True)
        ctl.on_escape()
        self.assertNotIn(("destroy",), ctl.effects)
        ctl2 = self.make(startup=False)
        ctl2.on_escape()
        self.assertIn(("destroy",), ctl2.effects)


class CloseTest(Base):
    """起動中に閉じたときの流れ。"""

    def setUp(self):
        super().setUp()
        self.started = []

    def holder(self, work, finish):
        self.started.append((work, finish))

    def test_close_while_busy_hides_then_destroys_quietly(self):
        self.add("a", "x")
        ctl = self.make(start_thread=self.holder, sync=False)
        ctl.lock = "mutex"
        ctl.restore_checked()
        self.assertTrue(ctl.busy)
        ctl.effects.clear()
        ctl.close()
        self.assertTrue(ctl.hidden_busy)
        self.assertEqual(ctl.effects, [("hide",)])
        self.assertEqual(self.released, ["mutex"])
        self.assertIsNone(ctl.lock)
        ctl.effects.clear()
        work, finish = self.started[0]
        work()
        finish()
        self.assertFalse(ctl.hidden_busy)  # destroy の前に旗を倒す
        self.assertEqual(ctl.effects[-1], ("destroy",))
        self.assertNotIn(("show",), ctl.effects)

    def test_close_while_busy_shows_again_on_failure(self):
        self.add("a", "x")
        self.launch_result = r.LaunchResult(
            "開けませんでした。", [], [], errors=["理由"], failures={"a": "理由"}
        )
        ctl = self.make(start_thread=self.holder, sync=False)
        ctl.restore_checked()
        ctl.close()
        ctl.effects.clear()
        work, finish = self.started[0]
        work()
        finish()
        self.assertFalse(ctl.hidden_busy)
        self.assertIn(("show",), ctl.effects)
        self.assertNotIn(("destroy",), ctl.effects)
        self.assertEqual(ctl.outbox[-1]["kind"], "error")
        self.assertEqual(ctl.modal, 1)

    def test_window_closing_decides_by_busy(self):
        self.add("a", "x")
        ctl = self.make(start_thread=self.holder, sync=False)
        ctl.restore_checked()
        self.assertFalse(ctl.on_window_closing())
        self.assertTrue(ctl.hidden_busy)
        self.assertEqual(ctl.effects, [])  # 窓のスレッドでは窓を動かす頼みを積まない
        work, finish = self.started[0]
        work()
        finish()
        self.assertFalse(ctl.busy)
        # destroy の頼みの後の closing は busy でないので通る
        self.assertTrue(ctl.on_window_closing())

    def test_all_opened_closes_after_delay(self):
        self.add("a", "x")
        clock = FakeClock()
        ctl = self.make(clock=clock)
        ctl.restore_checked()
        self.assertIsNotNone(ctl.close_at)
        self.assertFalse(ctl.tick())
        clock.t += w.CLOSE_DELAY_SEC
        self.assertTrue(ctl.tick())
        self.assertIn(("destroy",), ctl.effects)

    def test_thread_creation_failure_is_reported(self):
        self.add("a", "x")

        def boom(work, finish):
            raise RuntimeError("can't start new thread")

        ctl = self.make(start_thread=boom, sync=False)
        ctl.restore_checked()
        self.assertFalse(ctl.busy)
        self.assertIn("PC の資源が足りません", ctl.result_text)
        self.assertEqual(ctl.outbox[-1]["kind"], "error")


class FakeEvent:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, fn):
        self.handlers.append(fn)
        return self

    def fire(self):
        return [h() for h in self.handlers]


class FakeWindow:
    """窓の各メソッドが呼ばれた時に Api の鍵が空いているかを記録する。"""

    def __init__(self, api=None, renderer="edgechromium"):
        self.api = api
        self.calls = []
        self.scripts = []
        self.lock_free = []
        self.gui = types.SimpleNamespace(renderer=renderer)
        self.events = types.SimpleNamespace(closing=FakeEvent(), loaded=FakeEvent())
        self._on_top = True

    def _note(self, name):
        self.calls.append(name)
        if self.api is not None:
            ok = self.api._lock.acquire(blocking=False)
            if ok:
                self.api._lock.release()
            self.lock_free.append(ok)

    def destroy(self):
        self._note("destroy")

    def hide(self):
        self._note("hide")

    def show(self):
        self._note("show")

    def evaluate_js(self, script):
        self._note("evaluate_js")
        self.scripts.append(script)

    @property
    def on_top(self):
        return self._on_top

    @on_top.setter
    def on_top(self, v):
        self._note(f"on_top={v}")
        self._on_top = v


class ApiTest(Base):
    def make_api(self, inline=True, **kw):
        """inline: 窓の操作を順番待ちのスレッドを使わずその場で行う（結果をすぐ見るため）。"""
        ctl = self.make(**kw)
        api = w.Api(ctl)
        api._ops_inline = inline
        win = FakeWindow(api)
        api._window = win
        return ctl, api, win

    def test_public_attributes_are_methods_only(self):
        self.add("a", "x")
        _ctl, api, _win = self.make_api()
        public = [n for n in dir(api) if not n.startswith("_")]
        self.assertTrue(public)
        for n in public:
            self.assertTrue(callable(getattr(api, n)), n)

    def test_window_calls_happen_outside_lock(self):
        self.add("a", "x")
        self.add("b", "y")
        ctl, api, win = self.make_api(startup=True)
        started = []
        ctl.start_thread = lambda work, finish: started.append((work, finish))
        ctl.sync = False
        out = api.cancel_auto()
        self.assertIn("view", out)
        # 起動中に閉じる → hide、終わり（裏のスレッドの入口）→ destroy
        api.restore_checked()
        api.close()
        work, finish = started[0]
        work()
        api._push(lambda c: (finish(), True)[1])
        # 刻みから押し出す（evaluate_js）
        ctl.untop_at = ctl.clock()
        api._tick()
        self.assertIn("hide", win.calls)
        self.assertIn("destroy", win.calls)
        self.assertTrue(win.lock_free)
        self.assertTrue(all(win.lock_free), win.calls)

    def test_push_evaluates_when_changed(self):
        self.add("a", "x")
        clock = FakeClock()
        ctl, api, win = self.make_api(startup=True, clock=clock)
        api.page_ready()
        api._tick()
        self.assertNotIn("evaluate_js", win.calls)  # 変わっていなければ押し出さない
        clock.t += 1
        api._tick()
        self.assertIn("evaluate_js", win.calls)
        self.assertTrue(all(win.lock_free))
        # 秒が動いただけなら帯だけを送る（一覧・詳細は送らない）・ASCII だけの json
        payload = self.payload_of(win.scripts[-1])
        self.assertEqual(set(payload), {"seq", "auto"})
        self.assertEqual(payload["auto"]["time"], "4:59")
        self.assertTrue(win.scripts[-1].isascii())

    @staticmethod
    def payload_of(script):
        import json

        return json.loads(script[script.index("resumerPush(") + 12 : -1])

    def test_seq_increases_and_push_after_change_sends_view(self):
        self.add("a", "x")
        clock = FakeClock()
        ctl, api, win = self.make_api(startup=True, clock=clock)
        s1 = api.page_ready()["seq"]
        s2 = api.get_view()["seq"]
        self.assertGreater(s2, s1)
        clock.t += 300  # 時間が来て自動で押す（表示が変わる）
        api._tick()
        payload = self.payload_of(win.scripts[-1])
        self.assertIn("view", payload)
        self.assertGreater(payload["seq"], s2)

    def test_modal_blocks_operations_except_answer_and_close(self):
        self.add("a", "same")
        self.add("b", "free")
        self.running_names = {"same"}
        ctl, api, _win = self.make_api()
        out = api.select_last()
        self.assertEqual(ctl.modal, 1)
        before = self.checked(ctl)
        api.click("b", True)  # 問いの間は受け付けない
        api.key("enter")
        api.move(1)
        self.assertEqual(self.checked(ctl), before)
        self.assertEqual(self.launched, [])
        api.answer(out["asks"][0]["id"], None)
        self.assertEqual(ctl.modal, 0)
        api.click("b", True)
        self.assertNotIn("b", self.checked(ctl))
        ctl.select_last()
        api.close()  # 閉じるは問いの間も受け付ける
        self.assertIn("destroy", _win.calls)

    def test_pending_asks_are_resent_until_answered(self):
        """問いは答えるまで毎回の表示に載る（一度届かなくても次で届く）。"""
        self.add("a", "same")
        self.running_names = {"same"}
        ctl, api, _win = self.make_api()
        first = api.select_last()["asks"]
        self.assertEqual(len(first), 1)
        again = api.get_view()["asks"]
        self.assertEqual([q["id"] for q in again], [first[0]["id"]])
        api.answer(first[0]["id"], None)
        self.assertEqual(api.get_view()["asks"], [])

    def test_no_push_before_page_ready(self):
        self.add("a", "x")
        clock = FakeClock()
        ctl, api, win = self.make_api(startup=True, clock=clock)
        clock.t += 1
        api._tick()
        self.assertNotIn("evaluate_js", win.calls)
        api.page_ready()
        clock.t += 1
        api._tick()
        self.assertIn("evaluate_js", win.calls)

    def test_worker_does_not_block_on_hung_evaluate_js(self):
        """起動のスレッドの押し出しが evaluate_js で返らなくても、作業の終わりは待てる。"""
        self.add("a", "x")
        ctl, api, win = self.make_api(inline=False)
        api.page_ready()
        release = threading.Event()
        self.addCleanup(release.set)
        win.evaluate_js = lambda script: release.wait(30)
        ctl.sync = False
        api.restore_checked()
        self.assertTrue(api._join(timeout=10))
        self.assertFalse(ctl.busy)
        for t in api._threads:
            t.join(10)
            self.assertFalse(t.is_alive())  # daemon でない起動のスレッドは終わっている

    def test_join_times_out_and_logs(self):
        api = w.Api(self.make())
        api._work_done.append(threading.Event())
        with self.assertLogs(r.log, "WARNING"):
            self.assertFalse(api._join(timeout=0.05))

    def test_finish_failure_does_not_leave_hidden(self):
        self.add("a", "x")
        ctl, api, win = self.make_api(inline=False)
        api.page_ready()
        ctl.sync = False
        ctl.finish_restore = mock.Mock(side_effect=ValueError("反映の失敗"))
        gate = threading.Event()
        ctl.launcher = lambda items: (
            gate.wait(10),
            r.LaunchResult("x", [], []),
        )[1]
        api.restore_checked()
        api.close()  # 起動中に閉じる → 隠す
        self.assertTrue(ctl.hidden_busy)
        with self.assertLogs(r.log, "ERROR"):
            gate.set()
            self.assertTrue(api._join(timeout=10))
        self.assertFalse(ctl.busy)
        self.assertFalse(ctl.hidden_busy)
        for t in api._threads:
            t.join(10)
        # 窓の操作は順番待ちのスレッドなので、終わるのを待ってから見る
        self.assertTrue(api._drain())
        self.assertIn("show", win.calls)
        # 結果の欄とエラーの窓で知らせる
        self.assertIn("結果を反映できませんでした", ctl.result_text)
        self.assertIn(
            "結果を反映できませんでした", list(ctl.pending.values())[0][1]["text"]
        )

    def test_start_worker_failure_does_not_wait_after_close(self):
        """起動のスレッドを作れなかったら、閉じた後に待ち続けない（Api の道）。"""
        self.add("a", "x")
        ctl, api, _win = self.make_api()
        ctl.sync = False
        with mock.patch.object(
            w, "_start_worker", mock.Mock(side_effect=RuntimeError("can't start"))
        ):
            with self.assertLogs(r.log, "ERROR"):
                api.restore_checked()
        self.assertFalse(ctl.busy)
        self.assertEqual(api._work_done, [])
        self.assertTrue(api._join(timeout=0.1))
        self.assertIn("PC の資源が足りません", ctl.result_text)

    def test_push_view_failure_still_runs_effects(self):
        """隠した後の結果の反映で表示を組めなくても、閉じる頼みは実行する。"""
        self.add("a", "x")
        ctl, api, win = self.make_api()
        api.page_ready()
        started = []
        ctl.start_thread = lambda work, finish: started.append((work, finish))
        ctl.sync = False
        api.restore_checked()
        api.close()
        self.assertIn("hide", win.calls)
        ctl.view = mock.Mock(side_effect=ValueError("表示の失敗"))
        work, finish = started[0]
        work()
        with self.assertLogs(r.log, "ERROR"):
            api._push(lambda c: (finish(), True)[1])
        self.assertEqual(win.calls[-1], "destroy")
        # 刻みも同じ失敗で落ち続けない（例外を外へ出さない）
        ctl.closed = False
        with self.assertLogs(r.log, "ERROR"):
            ctl.effects.append(("on_top", False))
            api._tick()
        self.assertEqual(win.calls[-1], "on_top=False")

    def test_set_topmost_uses_setwindowpos_on_real_window(self):
        """本物の窓（native あり）は Form.TopMost を書かず、SetWindowPos を待たずに送る。"""
        handle = mock.Mock()
        handle.ToInt64.return_value = 0x1234
        form = types.SimpleNamespace(IsHandleCreated=True, Handle=handle)
        win = FakeWindow()
        win.native = form
        with mock.patch.object(
            w.ctypes.windll.user32, "SetWindowPos", return_value=1
        ) as swp:
            w.set_topmost(win, False)
            w.set_topmost(win, True)
        self.assertEqual(win.calls, [])  # pywebview の on_top は使わない
        (a0, b0, *_r0, f0), _ = swp.call_args_list[0]
        (_a1, b1, *_r1, _f1), _ = swp.call_args_list[1]
        self.assertEqual(a0.value, 0x1234)
        self.assertEqual(b0.value, ctypes.c_void_p(-2).value)  # HWND_NOTOPMOST
        self.assertEqual(b1.value, ctypes.c_void_p(-1).value)  # HWND_TOPMOST
        self.assertEqual(f0 & 0x4000, 0x4000)  # 窓のスレッドの返事を待たない
        # ハンドルがまだ無い窓には何もしない
        form.IsHandleCreated = False
        with mock.patch.object(w.ctypes.windll.user32, "SetWindowPos") as swp:
            w.set_topmost(win, True)
        swp.assert_not_called()
        self.assertEqual(win.calls, [])

    def test_ops_thread_start_failure_runs_inline(self):
        self.add("a", "x")
        _ctl, api, win = self.make_api(inline=False)
        with mock.patch.object(
            w.threading, "Thread", mock.Mock(side_effect=RuntimeError("no thread"))
        ):
            with self.assertLogs(r.log, "ERROR"):
                api._enqueue(("hide",))
        self.assertEqual(win.calls, ["hide"])

    def test_ops_keep_order_and_untop_after_show(self):
        self.add("a", "x")
        clock = FakeClock()
        ctl, api, win = self.make_api(inline=False, clock=clock)
        api._run_effects([("hide",)])
        api._out([("show",), ("on_top", True)], "window.resumerPush({})")
        self.assertTrue(api._drain())
        self.assertEqual(win.calls[-4:], ["hide", "show", "on_top=True", "evaluate_js"])
        self.assertEqual(ctl.untop_at, clock.t + w.MANUAL_TOP_SEC)
        # 閉じるときは書き換えない
        win.calls.clear()
        api._out([("destroy",)], "window.resumerPush({})")
        self.assertTrue(api._drain())
        self.assertEqual(win.calls, ["destroy"])

    def test_move_relative(self):
        self.add("a", "x")
        self.add("b", "y")
        self.add("c", "z", last=False, checked=False)
        ctl, api, _win = self.make_api()
        self.assertEqual(ctl.selected, "a")
        api.move(1)
        self.assertEqual(ctl.selected, "b")
        api.move(1)
        self.assertEqual(ctl.selected, w.SEP_ENDED)  # 区切りの行にも止まる
        api.move(5)
        self.assertEqual(ctl.selected, w.SEP_ENDED)  # 端で止まる
        api.move("home")
        self.assertEqual(ctl.selected, w.SEP_LAST)
        api.move("page_down", 2)
        self.assertEqual(ctl.selected, "b")
        api.move("end")
        self.assertEqual(ctl.selected, w.SEP_ENDED)
        api.move("page_up", 10)
        self.assertEqual(ctl.selected, w.SEP_LAST)
        api.move("nonsense")
        self.assertEqual(ctl.selected, w.SEP_LAST)

    def test_on_closing_hides_without_eval_when_busy(self):
        self.add("a", "x")
        ctl, api, win = self.make_api()
        ctl.start_thread = lambda work, finish: None
        ctl.sync = False
        api.restore_checked()
        win.calls.clear()  # 起動を始めたときの手前の固定の解除は除いて見る
        self.assertFalse(api._on_closing())
        self.assertEqual(win.calls, ["hide"])  # closing の中で evaluate_js を呼ばない
        api._destroying = True
        self.assertTrue(api._on_closing())

    def test_answer_through_api(self):
        self.add("a", "same")
        self.running_names = {"same"}
        ctl, api, _win = self.make_api()
        out = api.select_last()
        self.assertEqual(len(out["asks"]), 1)
        q = out["asks"][0]
        out2 = api.answer(q["id"], 0)
        self.assertEqual(out2["asks"], [])
        self.assertEqual(ctl.modal, 0)
        self.assertEqual(self.checked(ctl), {"a"})

    def test_logged_wrapper_logs_instead_of_raising(self):
        self.add("a", "x")
        ctl, api, _win = self.make_api()
        ctl.select = mock.Mock(side_effect=ValueError("試験の例外"))
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            with self.assertLogs(r.log, "ERROR") as logs:
                out = api.select("a")
        self.assertIn("error", out)
        self.assertIn("試験の例外", "\n".join(logs.output))
        self.assertEqual(err.getvalue(), "")


class RunGuiTest(Base):
    """run_gui の終了コード（K1）と受け口（K6）。"""

    REAL_HARD_EXIT = staticmethod(w._hard_exit)

    def fake_webview(self, renderer):
        mod = types.SimpleNamespace()
        mod.win = None

        def create_window(title, url, **kw):
            mod.win = FakeWindow(renderer=renderer)
            mod.kw = kw
            return mod.win

        def start(gui=None, debug=False):
            mod.gui = gui
            mod.win.events.loaded.fire()

        mod.create_window = create_window
        mod.start = start
        mod.renderer = renderer
        return mod

    def setUp(self):
        super().setUp()
        self.add("a", "x")
        for p in (
            mock.patch.object(r, "single_instance", lambda name: "mutex"),
            mock.patch.object(w, "_hard_exit", lambda *a: None),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_not_edgechromium_returns_failed_code(self):
        mod = self.fake_webview("mshtml")
        with self.assertLogs(r.log, "ERROR") as logs:
            code = w._run_gui(False, webview_mod=mod)
        self.assertEqual(code, r.GUI_FAILED_CODE)
        self.assertIn("destroy", mod.win.calls)
        self.assertIn("mshtml", "\n".join(logs.output))
        self.assertEqual(self.released, ["mutex"])

    def test_hard_exit_timer_is_armed_before_destroy(self):
        """destroy が固まっても終われるよう、強制終了の時限を先に仕掛ける。"""
        order = []

        class FakeTimer:
            def __init__(self, sec, fn):
                self.daemon = False

            def start(self):
                order.append("timer")

            def cancel(self):
                order.append("cancel")

        mod = self.fake_webview("mshtml")
        real_create = mod.create_window

        def create_window(title, url, **kw):
            win = real_create(title, url, **kw)
            win.destroy = lambda: order.append("destroy")
            return win

        mod.create_window = create_window
        with mock.patch.object(w.threading, "Timer", FakeTimer):
            with self.assertLogs(r.log, "ERROR"):
                w._run_gui(False, webview_mod=mod)
        # start() が戻ったら時限は取り消す
        self.assertEqual(order, ["timer", "destroy", "cancel"])

    def test_edgechromium_returns_zero(self):
        mod = self.fake_webview("edgechromium")
        code = w._run_gui(True, webview_mod=mod)
        self.assertEqual(code, 0)
        self.assertEqual(mod.gui, "edgechromium")
        self.assertTrue(mod.kw["on_top"])
        self.assertIsInstance(mod.kw["js_api"], w.Api)

    def test_startup_without_checked_returns_zero_without_window(self):
        self.cands[0].checked = False
        mod = self.fake_webview("edgechromium")
        self.assertEqual(w._run_gui(True, webview_mod=mod), 0)
        self.assertIsNone(mod.win)

    def test_exception_after_lock_releases_lock(self):
        """窓を作る途中の例外でも多重起動の印を外す（予備が黙って終わらないように）。"""
        mod = self.fake_webview("edgechromium")
        mod.create_window = mock.Mock(side_effect=RuntimeError("作れない"))
        with self.assertRaises(RuntimeError):
            w._run_gui(False, webview_mod=mod)
        self.assertEqual(self.released, ["mutex"])

    def test_hard_exit_manual_relaunches_tk(self):
        """手で開いた画面を強制終了するときは、印を外してから予備を起こす。"""
        hard_exit = self.REAL_HARD_EXIT  # setUp が w._hard_exit を差し替えるため
        ctl = types.SimpleNamespace(lock="mutex")
        calls = []
        with mock.patch.object(
            r, "relaunch_tk_gui", lambda: calls.append(list(self.released))
        ), mock.patch.object(
            w.os, "_exit", lambda code: calls.append(code)
        ), mock.patch.object(
            w.logging, "shutdown", lambda: None
        ):
            with self.assertLogs(r.log, "ERROR"):
                hard_exit(False, ctl)
            with self.assertLogs(r.log, "ERROR"):
                hard_exit(True, types.SimpleNamespace(lock="m2"))
        # 予備を起こす前に印を外している・ログオン時は起こさない
        self.assertEqual(calls, [["mutex"], r.GUI_FAILED_CODE, r.GUI_FAILED_CODE])
        self.assertIsNone(ctl.lock)

    def test_run_gui_failure_returns_failed_code(self):
        with mock.patch.object(
            r, "single_instance", mock.Mock(side_effect=RuntimeError("x"))
        ):
            with self.assertLogs(r.log, "ERROR"):
                self.assertEqual(w.run_gui(False), r.GUI_FAILED_CODE)

    def test_window_geometry_logical(self):
        g = w.window_geometry((0, 0, 1104))
        self.assertEqual(g, {"x": 40, "y": 0, "width": 1120, "height": 760})
        g = w.window_geometry((-2400, 10, 500))
        self.assertEqual(g["x"], -2360)
        self.assertEqual(g["height"], 500)
        self.assertEqual(w.window_geometry(None)["height"], 760)
        # 幅は作業領域の幅 −80 を上限に（最小 780）
        self.assertEqual(w.window_geometry((0, 0, 700, 1000))["width"], 920)
        self.assertEqual(w.window_geometry((0, 0, 700, 3440))["width"], 1120)
        self.assertEqual(w.window_geometry((0, 0, 700, 800))["width"], 780)

    def test_main_web_flag_uses_webgui(self):
        with mock.patch.object(r, "setup_logging", lambda: None), mock.patch.object(
            w, "run_gui", lambda startup=False: 42
        ):
            self.assertEqual(r.main(["gui", "--web"]), 42)
            # 既定（引数なし）も pywebview 版
            self.assertEqual(r.main(["gui"]), 42)
            self.assertEqual(r.main([]), 42)

    def test_main_tk_flag_uses_tkinter(self):
        import resumer_gui as tkgui

        with mock.patch.object(r, "setup_logging", lambda: None), mock.patch.object(
            tkgui, "run_gui", lambda startup=False: 43
        ), mock.patch.object(w, "run_gui", lambda startup=False: 42):
            self.assertEqual(r.main(["gui", "--tk"]), 43)

    def _main_env(self, web_code, tk_code):
        """main を偽の画面・偽の Popen・一時の DATA_DIR で動かす。起こしたコマンドを返す。"""
        import resumer_gui as tkgui

        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        cmds, opened = [], []

        def fake_popen(cmd, **kw):
            cmds.append(cmd)
            return object()

        for p in (
            mock.patch.object(r, "setup_logging", lambda: None),
            mock.patch.object(r, "DATA_DIR", td.name),
            mock.patch.object(r.subprocess, "Popen", fake_popen),
            mock.patch.object(
                w, "run_gui", lambda startup=False: opened.append("web") or web_code
            ),
            mock.patch.object(
                tkgui, "run_gui", lambda startup=False: opened.append("tk") or tk_code
            ),
        ):
            p.start()
            self.addCleanup(p.stop)
        return cmds, opened

    def test_main_manual_failure_relaunches_tk(self):
        """手で開いた pywebview 版が失敗したら、予備の tkinter 版を別のプロセスで出す。"""
        cmds, _ = self._main_env(r.GUI_FAILED_CODE, 0)
        with self.assertLogs(r.log, "WARNING"):
            self.assertEqual(r.main(["gui"]), 0)
        self.assertEqual(cmds[-1][-2:], ["gui", "--tk"])
        # ログオン時は常駐が出し直すので、ここでは出さずに失敗の終了コードを返す
        self.assertEqual(r.main(["gui", "--startup", "--web"]), r.GUI_FAILED_CODE)
        self.assertEqual(len(cmds), 1)

    def test_main_tk_failure_is_not_relaunched(self):
        """予備の tkinter 版自身が失敗しても、起こし合わない。"""
        cmds, _ = self._main_env(0, r.GUI_FAILED_CODE)
        self.assertEqual(r.main(["gui", "--tk"]), r.GUI_FAILED_CODE)
        self.assertEqual(cmds, [])

    def test_main_old_daemon_startup_means_tk(self):
        """--startup だけ＝既定が tkinter 版だった頃の常駐の出し直し。tkinter 版で開く。"""
        _, opened = self._main_env(r.GUI_FAILED_CODE, 0)
        self.assertEqual(r.main(["gui", "--startup"]), 0)
        self.assertEqual(r.main(["gui", "--startup", "--web"]), r.GUI_FAILED_CODE)
        self.assertEqual(opened, ["tk", "web"])

    def test_main_webgui_import_failure_relaunches_tk(self):
        """pywebview 版を読み込めないときも、手で開いたなら予備を出す。"""
        cmds, _ = self._main_env(0, 0)
        with mock.patch.dict(sys.modules, {"resumer_webgui": None}):
            with self.assertLogs(r.log, "WARNING"):
                self.assertEqual(r.main(["gui"]), 0)
        self.assertEqual(cmds[-1][-2:], ["gui", "--tk"])

    def test_excepthook_goes_to_log(self):
        saved = (threading.excepthook, list(logging.getLogger("pywebview").handlers))
        self.addCleanup(self._restore_hooks, saved)
        w.attach_logging()
        self.assertFalse(logging.getLogger("pywebview").propagate)

        def boom():
            raise ValueError("裏のスレッドの例外")

        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            with self.assertLogs(r.log, "ERROR") as logs:
                t = threading.Thread(target=boom)
                t.start()
                t.join()
        self.assertIn("裏のスレッドの例外", "\n".join(logs.output))
        self.assertEqual(err.getvalue(), "")

    @staticmethod
    def _restore_hooks(saved):
        threading.excepthook = saved[0]
        pv = logging.getLogger("pywebview")
        pv.handlers[:] = saved[1]
        pv.propagate = True

    def test_pywebview_logger_does_not_write_stderr(self):
        """import より前に受け口を付けると、pywebview の例外の記録が stderr に出ない（K6）。

        別のプロセスで本物の pywebview を import する（窓は作らない）。
        """
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        code = (
            "import sys, logging; sys.path.insert(0, %r)\n"
            "import resumer as r\n"
            "h = logging.StreamHandler(open(%r, 'w', encoding='utf-8'))\n"
            "r.log.addHandler(h)\n"
            "import resumer_webgui as w\n"
            "webview = w._import_webview()\n"
            "logging.getLogger('pywebview').error('試験の記録')\n"
            "h.flush()\n"
        ) % (here, os.path.join(self.td.name, "log.txt"))
        env = dict(os.environ, CLAUDE_RESUMER_DATA_DIR=os.path.join(self.td.name, "d"))
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("試験の記録", proc.stderr)
        with open(os.path.join(self.td.name, "log.txt"), encoding="utf-8") as fp:
            self.assertIn("試験の記録", fp.read())


class LazyTranscriptTest(Base):
    """会話ログの末尾は要る行だけ読む（畳んだ過去分は開くか選ぶまで読まない）。

    本物の read_transcript で、一時フォルダに置いた会話ログを読む（本物の記録は読まない）。
    """

    def setUp(self):
        super().setUp()
        self.reads: list[str] = []
        real = r.REAL_READ_TRANSCRIPT

        def counting(sid, projects_dir, index=None):
            self.reads.append(sid)
            return real(sid, projects_dir, index)

        # build_row は「本物か」を REAL_READ_TRANSCRIPT と比べるので、両方を数える関数にする
        for name in ("read_transcript", "REAL_READ_TRANSCRIPT"):
            p = mock.patch.object(r, name, counting)
            p.start()
            self.addCleanup(p.stop)
        self.items = []
        # 過去分を裏で読むスレッドは作らない。inline_read ならその場で読み、
        # そうでなければ runs に積む（試験が好きなときに走らせる）
        self.inline_read = True
        self.runs = []

        def start_reader(run):
            if self.inline_read:
                run()
            else:
                self.runs.append(run)

        p = mock.patch.object(w, "_start_reader", start_reader)
        p.start()
        self.addCleanup(p.stop)

    def log(self, sid, text, mode=""):
        """一時フォルダの projects に会話ログを書く。"""
        folder = os.path.join(self.td.name, "F--work")
        os.makedirs(folder, exist_ok=True)
        lines = [
            {"type": "user", "cwd": self.td.name, "message": {"content": text}},
            {"type": "custom-title", "customTitle": f"題-{sid}"},
        ]
        if mode:
            lines.append({"type": "permission-mode", "permissionMode": mode})
        with open(os.path.join(folder, sid + ".jsonl"), "w", encoding="utf-8") as f:
            for d in lines:
                f.write(json.dumps(d, ensure_ascii=False) + "\n")

    def fake_launch(self, items):
        self.items.append(items)
        return super().fake_launch(items)

    def setup_rows(self):
        self.add("last1", "n1", last=True)
        self.log("last1", "前回の依頼")
        for i in range(5):
            self.add(f"old{i}", f"o{i}", last=False, checked=False)
            self.log(f"old{i}", f"昔の依頼{i}", mode="bypassPermissions")
        self.add("nolog", "nl", last=False, checked=False)  # 会話ログが無い

    def test_collapsed_ended_rows_are_not_read(self):
        self.setup_rows()
        ctl = self.make()
        self.assertFalse(ctl.show_ended)
        self.assertEqual(self.reads, ["last1"])
        old = ctl.rows["old0"]
        self.assertFalse(old.loaded)
        # 読まなくても、開けるか（会話ログの有無）は表で決まる
        self.assertTrue(old.restorable)
        self.assertEqual(ctl.rows["nolog"].problem, "会話ログがありません")
        self.assertTrue(ctl.rows["nolog"].loaded)  # 読むものが無い
        # 読む前の表示は「—」で、壊れない
        cells = ctl.values(old)
        self.assertEqual((cells[4], cells[5]), ("—", "—"))
        self.assertIn("過去 14 日・6 件", ctl.ended_sep_values()[5])
        v = ctl.view()
        self.assertEqual(
            [x["id"] for x in v["rows"]][:3], [w.SEP_LAST, "last1", w.SEP_ENDED]
        )
        self.assertIn("前回の依頼", v["rows"][1]["cells"][5])

    def test_expanding_reads_ended_rows(self):
        self.setup_rows()
        ctl = self.make()
        self.reads.clear()
        ctl.on_click(w.SEP_ENDED, False)
        self.assertTrue(ctl.show_ended)
        self.assertEqual(sorted(self.reads), [f"old{i}" for i in range(5)])
        cells = ctl.values(ctl.rows["old3"])
        self.assertIn("昔の依頼3", cells[5])
        self.assertEqual(cells[1], "題-old3")
        # 畳んで開き直しても読み直さない（同じ読み込みの間）
        self.reads.clear()
        ctl.toggle_ended()
        ctl.toggle_ended()
        self.assertEqual(self.reads, [])
        # 再読み込みでは表を作り直し、開いたままなので読み直す
        # 再読み込みでは表を作り直すが、変わっていない会話ログは控えから使い、読み直さない
        ctl.reload()
        self.assertEqual(self.reads, [])
        self.assertIn("昔の依頼3", ctl.values(ctl.rows["old3"])[5])
        # 書き足された会話ログだけ読み直す（大きさ・更新時刻が変わる）
        self.log("old1", "新しい依頼")
        ctl.reload()
        self.assertEqual(self.reads, ["old1"])
        self.assertIn("新しい依頼", ctl.values(ctl.rows["old1"])[5])

    def test_lazy_rows_equal_eager_rows(self):
        """全部読んだ後の行は、今までの作り（全行をその場で読む）と同じ表示・引数になる。"""
        self.setup_rows()
        lazy = self.make()
        lazy.toggle_ended()
        with mock.patch.object(r, "REAL_READ_TRANSCRIPT", None):
            eager = self.make()  # 差し替えと見なされ、全行をその場で読む
            eager.toggle_ended()
        self.assertTrue(all(x.loaded for x in eager.rows.values()))
        self.assertEqual(lazy.view()["rows"], eager.view()["rows"])
        for sid in lazy.rows:
            with self.subTest(sid=sid):
                self.assertEqual(lazy.rows[sid].info, eager.rows[sid].info)
                self.assertEqual(lazy.rows[sid].args, eager.rows[sid].args)

    def test_selecting_reads_row_and_restore_carries_permission(self):
        """選んだ行は読み、チェックして開くと権限モードを引き継ぐ。"""
        self.setup_rows()
        ctl = self.make()
        ctl.toggle_ended()
        ctl.select("old2")
        ctl.toggle("old2")
        ctl.toggle_ended()  # 畳む
        # 2件の会話ログが書き足された（控えは使えない）
        self.log("old2", "書き足した依頼", mode="bypassPermissions")
        self.log("old3", "書き足した依頼3")
        self.reads.clear()
        ctl.reload()
        # 畳んだままでも、チェックの付いた行は読み直す。ほかの過去分（old3）は開くまで
        # 読まない。変わっていない会話ログ（last1）は控えから使う
        self.assertEqual(self.reads, ["old2"])
        self.assertFalse(ctl.rows["old3"].loaded)
        self.assertTrue(ctl.rows["old1"].loaded)
        self.assertIn("書き足した依頼", ctl.values(ctl.rows["old2"])[5])
        self.assertTrue(ctl.rows["old2"].checked)
        self.assertIn("--permission-mode", ctl.rows["old2"].args)
        ctl.select_none()
        ctl.rows["old2"].checked = True
        ctl.restore_checked()
        infos = {rec["session_id"]: info for rec, info in self.items[-1]}
        self.assertEqual(infos["old2"].permission_mode, "bypassPermissions")
        self.assertEqual(infos["old2"].title, "題-old2")

    def test_unread_checked_row_is_read_before_launch(self):
        """読んでいない行にチェックが付いても、開く前に読む（保険）。"""
        self.setup_rows()
        ctl = self.make()
        row = ctl.rows["old4"]
        self.assertFalse(row.loaded)
        row.checked = True
        ctl.update_plan()
        self.assertTrue(row.loaded)
        self.assertIn("--permission-mode", row.args)

    def test_no_last_rows_opens_and_reads_ended(self):
        """前回分が無いときは過去分を開いて出すので、そのときは読む（今までと同じ）。"""
        for i in range(3):
            self.add(f"old{i}", f"o{i}", last=False, checked=False)
            self.log(f"old{i}", f"昔の依頼{i}")
        ctl = self.make()
        self.assertTrue(ctl.show_ended)
        self.assertEqual(sorted(self.reads), ["old0", "old1", "old2"])
        self.assertEqual(ctl.selected, "old0")

    def test_load_failure_keeps_stub(self):
        """読む途中の例外は行を壊さない（場所だけの仮の情報のまま・ログへ）。"""
        self.setup_rows()
        ctl = self.make()
        row = ctl.rows["old1"]
        row._loader = mock.Mock(side_effect=ValueError("試験: 壊れた"))
        with self.assertLogs(r.log, level="ERROR"):
            self.assertTrue(row.load())
        self.assertTrue(row.loaded)
        self.assertTrue(row.restorable)
        # 読めなかったことが分かるように出す（「依頼の記録なし」と取り違えない）
        self.assertEqual(ctl.values(row)[4:6], ("—", "（会話ログを読めませんでした）"))

    def test_background_read_reports_progress_and_applies_on_tick(self):
        """過去分は裏で読み、読めた分を刻みで反映する（読む間は進み具合を出す）。"""
        self.setup_rows()
        clock = FakeClock()
        ctl = self.make(clock=clock, sync=False)
        self.inline_read = False
        self.reads.clear()
        ctl.on_click(w.SEP_ENDED, False)
        # 開いた時点では読まない（鍵の中で読まない）。行は「—」で出る
        self.assertEqual(self.reads, [])
        self.assertEqual(len(self.runs), 1)
        self.assertIn("会話ログを読んでいます 0/5", ctl.ended_sep_values()[5])
        self.assertEqual(ctl.values(ctl.rows["old0"])[5], "—")
        # 裏で2件だけ読めた: 刻みで反映して押し出す（最初の1回）
        ctl.reader.read_some(max_rows=2, max_sec=99)
        self.assertTrue(ctl.tick())
        self.assertTrue(ctl.rows["old0"].loaded)
        self.assertIn("2/5", ctl.ended_sep_values()[5])
        # 1秒たたないうちは、読めた分を反映しても押し出さない（長い一覧を毎回送らない）
        ctl.reader.read_some(max_rows=1, max_sec=99)
        clock.t += 0.3
        self.assertFalse(ctl.tick())
        self.assertTrue(ctl.rows["old2"].loaded)
        # 残りを読み終えたら、押し出して進み具合を消す
        self.runs[0]()
        self.assertTrue(ctl.tick())
        self.assertIsNone(ctl.reader)
        self.assertNotIn("読んでいます", ctl.ended_sep_values()[5])
        self.assertTrue(all(x.loaded for x in ctl.rows.values()))
        self.assertEqual(sorted(self.reads), [f"old{i}" for i in range(5)])

    def test_close_while_reading_stops_reader(self):
        """読んでいる途中でも閉じられる（読むのはやめる）。× でも同じ。"""
        self.setup_rows()
        ctl = self.make(sync=False)
        self.inline_read = False
        ctl.toggle_ended()
        reader = ctl.reader
        ctl.close()
        self.assertTrue(reader.stopped)
        self.assertIn(("destroy",), ctl.effects)
        self.runs[0]()  # 止めた後に走っても何も読まない
        self.assertEqual(reader.read_count, 0)
        ctl2 = self.make(sync=False)
        ctl2.toggle_ended()
        reader2 = ctl2.reader
        self.assertTrue(ctl2.on_window_closing())
        self.assertTrue(reader2.stopped)

    def test_collapse_and_reload_stop_reader_but_keep_read_rows(self):
        self.setup_rows()
        ctl = self.make(sync=False)
        self.inline_read = False
        ctl.toggle_ended()
        ctl.reader.read_some(max_rows=2, max_sec=99)
        ctl.tick()
        reader = ctl.reader
        ctl.toggle_ended()  # 畳む
        self.assertTrue(reader.stopped)
        self.assertIsNone(ctl.reader)
        self.assertTrue(ctl.rows["old0"].loaded)  # 読めた分は残る
        ctl.toggle_ended()  # 開き直すと残りだけ読む
        self.assertEqual(len(ctl.reader.rows), 3)
        reader = ctl.reader
        ctl.reload()
        self.assertTrue(reader.stopped)

    def test_restore_before_read_finishes_reads_row_first(self):
        """読み終える前に開く行も、起動の直前に読む（権限モードを取りこぼさない）。"""
        self.setup_rows()
        ctl = self.make(sync=False)
        self.inline_read = False
        ctl.toggle_ended()
        ctl.sync = True  # 起動はその場で（読みは裏のまま）
        row = ctl.rows["old3"]
        self.assertFalse(row.loaded)
        ctl.select_none()
        row.checked = True
        ctl.restore_checked()
        infos = {rec["session_id"]: info for rec, info in self.items[-1]}
        self.assertEqual(infos["old3"].permission_mode, "bypassPermissions")
        # 裏で後から読めた結果は、もう読んだ行には重ねない
        self.runs[0]()
        ctl.tick()
        self.assertEqual(ctl.rows["old3"].info.permission_mode, "bypassPermissions")

    def test_api_lock_is_free_while_reading(self):
        """裏で読んでいる間、鍵は持たない（× の閉じる手続きが鍵を取れる）。"""
        self.setup_rows()
        ctl = self.make(sync=False)
        self.inline_read = False
        api = w.Api(ctl)
        api._ops_inline = True
        api._call(lambda c: c.toggle_ended())
        self.assertIsNotNone(ctl.reader)
        self.assertTrue(api._lock.acquire(timeout=0.1))
        api._lock.release()


if __name__ == "__main__":
    unittest.main()
