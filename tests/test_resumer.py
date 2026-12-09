"""resumer の判定ロジックのテスト（標準の unittest）。

実行: python -m unittest discover -s tests -v
"""

import importlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 試験は本物の常駐の設定（%LOCALAPPDATA% の config.json）を読まない。無いパスへ向けておき、
# 連携アプリの試験は個別に一時の設定ファイルへ向け直す（作らないパスなのでファイルは残らない）
os.environ["CLAUDE_RESUMER_CONFIG"] = os.path.join(
    tempfile.gettempdir(), "claude-resumer-test-no-config", "config.json"
)

import resumer as r  # noqa: E402

# 試験は本物の別口座の作業場の設定（trial_roles.json）を読まない
# （読むとその隣に trial_roles.lastgood.json・error.txt を書くため）。別口座の作業場の試験は個別に差し替える
r.load_trial_conf = lambda: None

SID_A = "11111111-1111-1111-1111-111111111111"
SID_B = "22222222-2222-2222-2222-222222222222"
SID_C = "33333333-3333-3333-3333-333333333333"


def live(sid, cwd="F:\\work\\a", name="", pid=100):
    return r.LiveSession(session_id=sid, pid=pid, proc_start=1, cwd=cwd, name=name)


class TestRecordAndClassify(unittest.TestCase):
    def test_previous_run_alive_sessions_are_checked(self):
        """前回の常駐が最後まで見ていたセッションは、チェック済みの候補になる。"""
        st = r.empty_state()
        r.record_tick(st, [live(SID_A), live(SID_B)], "20261005-090000", 1000)
        r.record_tick(st, [live(SID_A), live(SID_B)], "20261005-090000", 1060)
        # 再起動後の常駐（まだ何も動いていない）
        r.record_tick(st, [], "20261005-100000", 5000)
        cands, prev, end = r.classify(st, set(), 5000, logon=r.LogonInfo(None, 4900))
        self.assertEqual(prev, "20261005-090000")
        self.assertEqual(end, 1060)
        self.assertEqual(
            {c.record["session_id"] for c in cands if c.checked}, {SID_A, SID_B}
        )

    def test_closed_earlier_is_unchecked(self):
        """前回の途中で閉じたものは「以前に終了」で未チェック。"""
        st = r.empty_state()
        r.record_tick(st, [live(SID_A), live(SID_B)], "run1", 1000)
        r.record_tick(st, [live(SID_A)], "run1", 1000 + 3600)
        r.record_tick(st, [], "run2", 9000)
        cands, _, _ = r.classify(st, set(), 9000)
        by = {c.record["session_id"]: c for c in cands}
        self.assertTrue(by[SID_A].checked)
        self.assertEqual(by[SID_A].group, r.GROUP_LAST)
        self.assertFalse(by[SID_B].checked)
        self.assertEqual(by[SID_B].group, r.GROUP_ENDED)

    def test_shutdown_race_within_grace(self):
        """シャットダウン中に一足先に消えたセッションも、猶予内なら前回終了時の扱い。"""
        st = r.empty_state()
        r.record_tick(st, [live(SID_A), live(SID_B)], "run1", 1000)
        r.record_tick(st, [live(SID_A)], "run1", 1060)  # B だけ先に落ちた
        r.record_tick(st, [], "run1", 1120)  # A も落ちた（セッション0件の tick）
        r.record_tick(st, [], "run2", 9000)
        cands, _, end = r.classify(st, set(), 9000)
        self.assertEqual(end, 1060)  # 0件の tick は終了時刻に数えない
        self.assertEqual(
            {c.record["session_id"] for c in cands if c.checked}, {SID_A, SID_B}
        )

    def test_closed_all_then_used_for_hours(self):
        """全部閉じてから6時間使って再起動しても、閉じたものをチェック済みで出さない。

        （見直しで再現した失敗シナリオ）
        """
        st = r.empty_state()
        r.record_tick(st, [live(SID_A), live(SID_B)], "run1", 1000)
        for t in range(1060, 1000 + 6 * 3600, 60):
            r.record_tick(st, [], "run1", t)
        r.record_tick(st, [], "run2", 1000 + 7 * 3600)
        cands, _, end = r.classify(st, set(), 1000 + 7 * 3600)
        self.assertIsNone(end)
        self.assertFalse(any(c.checked for c in cands))
        self.assertEqual({c.group for c in cands}, {r.GROUP_ENDED})

    def test_daemon_restart_in_same_logon(self):
        """同じログオン中に常駐だけ起動し直しても、前回終了時の扱いにしない。

        （見直しで再現した失敗シナリオ: 止まっていた間に閉じた B がチェック済みで出た）
        """
        same = r.LogonInfo("1:111", 500)
        st = r.empty_state()
        r.record_tick(st, [live(SID_A), live(SID_B)], "run1", 1000, same.key)
        # 常駐が 1000 で落ち、2時間後に起動し直した。A はまだ動いている
        r.record_tick(st, [live(SID_A)], "run2", 1000 + 7200, same.key)
        cands, _, end = r.classify(st, {SID_A}, 1000 + 7200, logon=same)
        self.assertIsNone(end)
        self.assertFalse(any(c.checked for c in cands))
        # ログオフ・再起動をまたいでいれば（別のログオン）前回扱い
        other = r.LogonInfo("1:222", 1100)
        cands, _, end = r.classify(st, {SID_A}, 1000 + 7200, logon=other)
        self.assertEqual([c.record["session_id"] for c in cands if c.checked], [SID_B])

    def test_restart_after_partial_restore_keeps_previous_logon(self):
        """前回分の一部だけ戻したあと常駐を起動し直しても、残りは前回分のまま。

        （再レビューで見つかった新しい不具合: 前回が「同じログオン中の常駐」に
        すり替わり、まだ戻していない B が灰色・未チェックに落ちていた）
        """
        prev_logon, now_logon = "1:111", "1:222"
        st = r.empty_state()
        r.record_tick(st, [live(SID_A), live(SID_B)], "runA", 1000, prev_logon)
        # 再起動後の常駐 runB。A だけ戻した
        r.record_tick(st, [live(SID_A)], "runB", 5000, now_logon)
        # runB が落ち、「記録を始める」で runC を起動
        r.record_tick(st, [live(SID_A)], "runC", 9000, now_logon)
        cands, prev, _ = r.classify(st, {SID_A}, 9000, r.LogonInfo(now_logon, 4000))
        self.assertEqual(prev, "runA")
        self.assertEqual([c.record["session_id"] for c in cands if c.checked], [SID_B])
        # 常駐が止まったまま画面を開いた場合（current_run=None）も同じ
        st["current_run"] = None
        cands, prev, _ = r.classify(st, {SID_A}, 9000, r.LogonInfo(now_logon, 4000))
        self.assertEqual(prev, "runA")
        self.assertEqual([c.record["session_id"] for c in cands if c.checked], [SID_B])

    def test_logon_key_beats_clock(self):
        """ログオンは識別値の一致で比べる。時計がずれていても判定が変わらない。"""
        st = r.empty_state()
        r.record_tick(st, [live(SID_A)], "runA", 50_000, "1:111")
        r.record_tick(st, [], "runB", 60_000, "1:222")  # 今回の常駐
        # ログオン時刻が前回の最後の記録より「前」に見える（時計が遅れていた）が、別のログオン
        cands, prev, _ = r.classify(st, set(), 60_000, r.LogonInfo("1:222", 10_000))
        self.assertEqual(prev, "runA")
        self.assertTrue(cands[0].checked)

    def test_long_shutdown_still_counts(self):
        """シャットダウンが数分止まって常駐だけ記録を続けても、前回分を落とさない。"""
        st = r.empty_state()
        r.record_tick(st, [live(SID_A)], "run1", 1000)
        for t in range(1060, 1000 + 8 * 60, 60):  # 8分間、セッション0件で記録が続いた
            r.record_tick(st, [], "run1", t)
        r.record_tick(st, [], "run2", 9000)
        cands, _, end = r.classify(st, set(), 9000)
        self.assertEqual(end, 1000)
        self.assertTrue(cands[0].checked)

    @unittest.skipIf(
        r.process_win_sessions().get(os.getpid()) == 0,
        "セッション0（サービス等）ではログオン時刻が取れないため、実機の確かめを飛ばす",
    )
    def test_current_logon_is_readable(self):
        """実機: いまのログオンの識別値が取れる（セッション番号:ログオン時刻）。"""
        lo = r.current_logon()
        self.assertIsNotNone(lo.key)
        self.assertRegex(lo.key, r"^\d+:\d+$")
        self.assertLess(lo.time, __import__("time").time())

    def test_clock_going_back_does_not_swap_previous_run(self):
        """起動直後に時計が巻き戻って run の ID が前回より小さくなっても取り違えない。"""
        st = r.empty_state()
        r.record_tick(st, [live(SID_C)], "20261005-090000", 100)
        r.record_tick(st, [live(SID_A)], "20261005-120000", 1000)
        r.record_tick(st, [], "20261005-110000", 2000)  # 今回（ID は小さい）
        cands, prev, _ = r.classify(st, set(), 2000)
        self.assertEqual(prev, "20261005-120000")
        self.assertEqual([c.record["session_id"] for c in cands if c.checked], [SID_A])

    def test_running_sessions_excluded(self):
        st = r.empty_state()
        r.record_tick(st, [live(SID_A), live(SID_B)], "run1", 1000)
        r.record_tick(st, [live(SID_A)], "run2", 2000)
        cands, _, _ = r.classify(st, {SID_A}, 2000)
        self.assertEqual([c.record["session_id"] for c in cands], [SID_B])

    def test_restored_sessions_do_not_shift_previous_run(self):
        """前回分を全部復元しても、さらに前の常駐が「前回」に繰り上がらない。"""
        st = r.empty_state()
        r.record_tick(st, [live(SID_C)], "run0", 100)
        r.record_tick(st, [live(SID_A)], "run1", 1000)
        r.record_tick(st, [live(SID_A)], "run2", 2000)  # A を復元して run2 に移った
        cands, prev, _ = r.classify(st, {SID_A}, 2000)
        self.assertEqual(prev, "run1")
        self.assertFalse(any(c.checked for c in cands))  # run0 の C は未チェック

    def test_no_daemon_running_uses_last_run(self):
        """常駐が動いていない（current_run=None）なら、最後の常駐が前回。"""
        st = r.empty_state()
        r.record_tick(st, [live(SID_A)], "run1", 1000)
        st["current_run"] = None
        cands, prev, _ = r.classify(st, set(), 2000, logon=r.LogonInfo(None, 1500))
        self.assertEqual(prev, "run1")
        self.assertTrue(cands[0].checked)

    def test_old_history_hidden(self):
        st = r.empty_state()
        r.record_tick(st, [live(SID_A)], "run1", 1000)
        r.record_tick(st, [live(SID_B)], "run2", 1000 + 20 * 86400)
        r.record_tick(st, [], "run3", 1000 + 21 * 86400)
        cands, _, _ = r.classify(st, set(), 1000 + 21 * 86400)
        self.assertEqual([c.record["session_id"] for c in cands], [SID_B])


class TestThirdReview(unittest.TestCase):
    """3回目の評価で見つかった失敗シナリオ。"""

    def test_double_reboot_keeps_previous_sessions(self):
        """再起動の直後に何も開かずもう一度再起動しても、前回分は前回分のまま。"""
        st = r.empty_state()
        r.record_tick(st, [live(SID_A), live(SID_B)], "R1", 1000, "1:111")
        r.record_tick(st, [], "R2", 2000, "1:222")  # 何も開かずに再起動
        r.record_tick(st, [], "R3", 3000, "1:333")  # いま
        cands, prev, _ = r.classify(st, set(), 3000, r.LogonInfo("1:333", 2900))
        self.assertEqual(prev, "R1")
        self.assertEqual(
            {c.record["session_id"] for c in cands if c.checked}, {SID_A, SID_B}
        )

    def test_offer_again_on_next_logon(self):
        """前回分を戻さずに再起動したら、次のログオンでも画面を出す。同じログオンでは1回。"""
        st = r.empty_state()
        r.record_tick(st, [live(SID_A)], "R1", 1000, "1:111")
        calls = []
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        saved = (r.subprocess.Popen, r.save_json, r.DATA_DIR)
        r.subprocess.Popen = lambda cmd, **kw: calls.append(cmd)
        r.save_json = lambda path, data, **kw: None
        r.DATA_DIR = td.name  # stderr の受け皿を本物の置き場に作らない
        try:
            r.record_tick(st, [], "R2", 2000, "1:222")
            self.assertTrue(
                r.maybe_offer_restore(st, set(), 2000, r.LogonInfo("1:222", 1900))
            )
            # 同じログオンで常駐を起動し直しても二度は出さない
            r.record_tick(st, [], "R2b", 2100, "1:222")
            self.assertFalse(
                r.maybe_offer_restore(st, set(), 2100, r.LogonInfo("1:222", 1900))
            )
            # 次のログオン（何も戻さずに再起動した）ではまた出す
            r.record_tick(st, [], "R3", 3000, "1:333")
            self.assertTrue(
                r.maybe_offer_restore(st, set(), 3000, r.LogonInfo("1:333", 2900))
            )
        finally:
            r.subprocess.Popen, r.save_json, r.DATA_DIR = saved
        self.assertEqual(len(calls), 2)

    def test_no_offer_when_same_names_already_running(self):
        """前回分がすべて「同じ名前のものが実行中」なら、ログオン時の画面は出さない。"""
        st = r.empty_state()
        rec_live = r.LiveSession(SID_A, 100, 1, "F:\\w", name="job", name_source="user")
        r.record_tick(st, [rec_live], "R1", 1000, "1:111")
        r.record_tick(st, [], "R2", 2000, "1:222")
        calls = []
        saved = (r.subprocess.Popen, r.save_json)
        r.subprocess.Popen = lambda cmd, **kw: calls.append(cmd)
        r.save_json = lambda path, data, **kw: None
        try:
            offered = r.maybe_offer_restore(
                st, set(), 2000, r.LogonInfo("1:222", 1900), {"job"}
            )
        finally:
            r.subprocess.Popen, r.save_json = saved
        self.assertFalse(offered)
        self.assertEqual(calls, [])

    def test_future_record_is_not_previous_forever(self):
        """時計が未来に進んでいたときの記録は、時計が戻ったあと前回に選ばない。"""
        st = r.empty_state()
        r.record_tick(st, [live(SID_A)], "R1", 1000, "1:111")
        r.record_tick(st, [live(SID_C)], "Rfuture", 10_000_000, "1:222")
        r.record_tick(st, [], "R3", 2000, "1:333")
        cands, prev, _ = r.classify(st, set(), 2000, r.LogonInfo("1:333", 1900))
        self.assertEqual(prev, "R1")
        # 未来の時刻で記録しても、それを基準に本物の記録を消していない
        self.assertIn(SID_A, st["sessions"])

    def test_records_are_trimmed_by_count_not_time(self):
        """記録は新しいほうから件数で残す。時計がどうずれても全部は消えない。"""
        st = r.empty_state()
        n = r.MAX_SESSIONS + 20
        sids = [f"{i:08d}-0000-0000-0000-000000000000" for i in range(n)]
        for i, sid in enumerate(sids):
            r.record_tick(st, [live(sid)], f"R{i:04d}", 1000 + i, "1:111")
        self.assertEqual(len(st["sessions"]), r.MAX_SESSIONS)
        self.assertEqual(len(st["runs"]), r.MAX_RUNS)
        self.assertNotIn(sids[0], st["sessions"])  # いちばん古いものから消える
        self.assertIn(sids[-1], st["sessions"])
        # 1年先へ飛んだ時刻で記録しても、それまでの記録が消えない
        r.record_tick(st, [], "Rfuture", 1000 + 400 * 86400, "1:999")
        self.assertEqual(len(st["sessions"]), r.MAX_SESSIONS)

    def test_long_run_without_sessions_means_no_previous(self):
        """戻さないと決めて、何も開かずに長く使ってから再起動したら、前回分は出さない。

        （4回目の評価: 戻さなかった前回分がログオンのたびに出続けていた）
        """
        st = r.empty_state()
        r.record_tick(st, [live(SID_A)], "RA", 1000, "1:A")
        for t in range(2000, 2000 + 8 * 3600, 600):  # ログオンB: 8時間、何も開かない
            r.record_tick(st, [], "RB", t, "1:B")
        r.record_tick(st, [], "RC", 40_000, "1:C")
        cands, prev, end = r.classify(st, set(), 40_000, r.LogonInfo("1:C", 39_900))
        self.assertEqual(prev, "RB")
        self.assertIsNone(end)
        self.assertFalse(any(c.checked for c in cands))

    def test_brief_run_measured_by_ticks_not_clock(self):
        """何も開かずに数分で再起動した常駐は、途中で時計が9時間補正されても短いとみなす。"""
        st = r.empty_state()
        r.record_tick(st, [live(SID_A)], "RA", 1000, "1:A")
        r.record_tick(st, [], "RB", 2000, "1:B")
        r.record_tick(st, [], "RB", 2000 + 9 * 3600, "1:B")  # NTP で9時間進んだ
        r.record_tick(st, [], "RC", 50_000, "1:C")
        cands, prev, _ = r.classify(st, set(), 50_000, r.LogonInfo("1:C", 49_000))
        self.assertEqual(prev, "RA")
        self.assertTrue(cands[0].checked)

    def test_offer_tag_without_logon_key_is_stable(self):
        """識別値が取れない環境で常駐を起動し直しても、印が変わらず二度は出さない。"""
        lo = r.LogonInfo(None, 1900.0)
        self.assertEqual(r.offer_tag("RA", lo), r.offer_tag("RA", lo))
        self.assertEqual(r.offer_tag("RA", r.LogonInfo(None, None)), "RA")

    def test_interrupt_marker_is_not_a_request(self):
        """Esc で中断した印は「最後の依頼」にしない。"""
        lines = [
            json.dumps({"type": "user", "message": {"content": "本来の依頼"}}),
            json.dumps(
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {"type": "text", "text": "[Request interrupted by user]"}
                        ]
                    },
                }
            ),
        ]
        self.assertEqual(r.parse_transcript_lines(lines).last_user, "本来の依頼")


class TestManagedSticky(unittest.TestCase):
    def test_managed_flag_kept_while_same_process(self):
        """台帳が一時的に読めなかった回でも、同じプロセスなら「管理」を引き継ぐ。"""
        st = r.empty_state()
        s = live(SID_A, pid=100)
        s.managed = True
        r.record_tick(st, [s], "R1", 1000)
        s2 = live(SID_A, pid=100)  # 台帳を読めず managed=False で見えた回
        r.record_tick(st, [s2], "R1", 1060)
        self.assertTrue(st["sessions"][SID_A]["managed"])
        s3 = live(SID_A, pid=200)  # 別のプロセス（起こし直された）なら引き継がない
        r.record_tick(st, [s3], "R1", 1120)
        self.assertFalse(st["sessions"][SID_A]["managed"])


class TestStateFile(unittest.TestCase):
    def test_missing_file_is_empty(self):
        with tempfile.TemporaryDirectory() as d:
            st = r.load_state(os.path.join(d, "state.json"))
            self.assertEqual(st["sessions"], {})

    def test_broken_file_is_backed_up_not_lost(self):
        """壊れた状態ファイルは黙って捨てず、複製を残してから空で始める。"""
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "state.json")
            with open(p, "w", encoding="utf-8") as f:
                f.write('{"sessions": {壊れ')
            st = r.load_state(p, wait=0)
            self.assertEqual(st["sessions"], {})
            baks = [x for x in os.listdir(d) if x.startswith("state.json.bak-")]
            self.assertEqual(len(baks), 1)

    def test_locked_file_raises_instead_of_empty(self):
        """ロックで読めないときは空で始めず例外にする（あとの保存で記録を消さないため）。"""
        import msvcrt

        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "state.json")
            st = r.empty_state()
            r.record_tick(st, [live(SID_A)], "run1", 1000)
            r.save_json(p, st)
            size = os.path.getsize(p)
            with open(p, "r+b") as f:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, size)
                try:
                    with self.assertRaises(r.StateUnavailable):
                        r.load_state(p, wait=0)
                finally:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, size)
            # ロックが外れれば元の記録が読める（消えていない）
            self.assertIn(SID_A, r.load_state(p)["sessions"])

    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "state.json")
            st = r.empty_state()
            r.record_tick(st, [live(SID_A)], "run1", 1000)
            r.save_json(p, st)
            self.assertEqual(r.load_state(p)["sessions"][SID_A]["run_id"], "run1")


class TestLaunchGuard(unittest.TestCase):
    """同じセッションを二重に開かないこと。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = (
            r.LAUNCHED_PATH,
            r.subprocess.Popen,
            r.shutil.which,
            r.process_win_sessions,
        )
        r.LAUNCHED_PATH = os.path.join(self.tmp.name, "launched.json")
        self.calls = []
        r.subprocess.Popen = lambda cmd, **kw: self.calls.append(cmd)
        r.shutil.which = lambda name: "wt.exe" if name == "wt.exe" else None
        # デスクトップ（セッション1）から開く扱いにする。試験をセッション0（サービス・
        # 画面の無い所から起こしたもの）で走らせても、タブで開く道を確かめられるように
        r.process_win_sessions = lambda: {os.getpid(): 1}

    def tearDown(self):
        (
            r.LAUNCHED_PATH,
            r.subprocess.Popen,
            r.shutil.which,
            r.process_win_sessions,
        ) = self.saved
        self.tmp.cleanup()

    def item(self, sid):
        rec = {"session_id": sid, "cwd": "F:\\w", "name": "", "flags": []}
        return (rec, None)

    def test_running_session_is_skipped(self):
        res = r.launch([self.item(SID_A), self.item(SID_B)], running_ids={SID_A})
        self.assertEqual(res.launched, [SID_B])
        self.assertEqual(res.skipped, [SID_A])
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn(SID_A, self.calls[0])

    def test_clock_going_back_does_not_block_for_hours(self):
        """開いた直後に時計が戻っても、何時間も「直前に開いた」扱いにならない。"""
        r.remember_launched([SID_A], 10_000)
        self.assertEqual(r.recently_launched(10_060), {SID_A})
        self.assertEqual(r.recently_launched(9_000), set())  # 時計が戻った

    def test_named_window(self):
        """1件ずつ開いても同じ窓のタブにまとまるよう、名前付きの窓に開く。"""
        r.launch([self.item(SID_A)], running_ids=set())
        self.assertEqual(self.calls[0][:3], ["wt.exe", "-w", r.WT_WINDOW])

    def test_second_launch_right_after_is_skipped(self):
        """開いた直後（claude がまだ実行中に見えない間）にもう一度押しても開かない。"""
        r.launch([self.item(SID_A)], running_ids=set())
        res = r.launch([self.item(SID_A)], running_ids=set())
        self.assertEqual(res.launched, [])
        self.assertEqual(res.skipped, [SID_A])
        self.assertEqual(len(self.calls), 1)


class TestSessionFiles(unittest.TestCase):
    def test_reads_and_filters(self):
        with tempfile.TemporaryDirectory() as d:

            def put(name, data):
                with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                    f.write(data if isinstance(data, str) else json.dumps(data))

            # procStart は FILETIME。UNIX 時刻 1000 秒に相当する値
            ft = r.FILETIME_EPOCH_OFFSET + 1000 * 10_000_000
            put(
                "1.json",
                {
                    "pid": 1,
                    "sessionId": SID_A,
                    "cwd": "C:\\a",
                    "kind": "interactive",
                    "procStart": str(ft),
                },
            )
            put("2.json", {"pid": 2, "sessionId": SID_B, "cwd": "C:\\b", "kind": "sdk"})
            put(
                "3.json",
                {"pid": 3, "sessionId": SID_C, "cwd": "C:\\c", "kind": "interactive"},
            )
            put("4.json", "{壊れた")
            put("6.json", {"pid": "abc", "sessionId": SID_C})  # pid が数値でない
            put("5.key", "x")
            recs = r.read_session_files(d)
            self.assertEqual(len(recs), 3)
            procs = {
                1: r.ClaudeProc(1, 1000.0, ["claude.exe", "--model", "opus"], None),
                2: r.ClaudeProc(2, 5.0, None, None),
            }
            got = r.live_sessions(recs, procs, d)
            self.assertEqual([s.session_id for s in got], [SID_A])
            self.assertEqual(got[0].proc_start, ft)
            # json のあるセッションも、コマンドラインが読めれば起動時の引数を引き継ぐ
            self.assertEqual(got[0].flags, ["--model", "opus"])

    def test_pid_reuse_rejected(self):
        """PID が同じでも起動時刻が違えば別のプロセス（PID 再利用）。"""
        ft = r.FILETIME_EPOCH_OFFSET + 1000 * 10_000_000
        self.assertTrue(r.same_process(r.ClaudeProc(1, 1000.0, None, None), ft))
        self.assertFalse(r.same_process(r.ClaudeProc(1, 2000.0, None, None), ft))
        self.assertFalse(r.same_process(None, ft))

    def test_cmdline_only_session(self):
        """json を書かない古い版は、--resume 付きのコマンドラインから拾う。-p は除く。"""
        procs = {
            7: r.ClaudeProc(
                7,
                1.0,
                ["claude.exe", "--resume", SID_B, "--dangerously-skip-permissions"],
                "F:\\w",
            ),
            8: r.ClaudeProc(8, 1.0, ["claude.exe", "-p", "--resume", SID_C], "F:\\w"),
            9: r.ClaudeProc(9, 1.0, ["claude.exe"], "F:\\w"),
        }
        got = r.live_sessions([], procs, "Z:\\none")
        self.assertEqual([s.session_id for s in got], [SID_B])
        self.assertEqual(got[0].flags, ["--dangerously-skip-permissions"])
        self.assertEqual(got[0].source, "cmdline")

    def test_scan_real_processes(self):
        """実機の走査: 自分（python）は claude ではないので入らない。"""
        procs = r.scan_claude_processes()
        self.assertNotIn(os.getpid(), procs)

    def test_desktop_app_excluded(self):
        self.assertTrue(r.is_claude_cli_image("C:\\Users\\x\\.local\\bin\\claude.exe"))
        self.assertTrue(r.is_claude_cli_image("claude.exe"))
        self.assertFalse(
            r.is_claude_cli_image(
                "C:\\Program Files\\WindowsApps\\Claude_2\\app\\claude.exe"
            )
        )
        self.assertFalse(r.is_claude_cli_image("C:\\x\\lghub_updater.exe"))
        # 自動更新で改名された本体（実測: claude.exe.old.1790277588006.23140）
        self.assertTrue(
            r.is_claude_cli_image(
                "C:\\u\\.local\\bin\\claude.exe.old.1790277588006.23140"
            )
        )
        self.assertFalse(r.is_claude_cli_image(None))


class TestArgv(unittest.TestCase):
    def test_parse(self):
        p = r.parse_argv(
            ["C:\\u\\claude.exe", "--resume", SID_A, "--dangerously-skip-permissions"]
        )
        self.assertEqual(p["session_id"], SID_A)
        self.assertEqual(p["flags"], ["--dangerously-skip-permissions"])

    def test_parse_name_and_mode(self):
        p = r.parse_argv(
            ["claude.exe", "-n", "my job", "-r", SID_B, "--permission-mode=plan"]
        )
        self.assertEqual(p["name"], "my job")
        self.assertEqual(p["session_id"], SID_B)
        self.assertEqual(p["flags"], ["--permission-mode", "plan"])

    def test_prompt_after_double_dash_ignored(self):
        """-- の後ろは最初の依頼文。中に引数らしき文字があっても読まない。"""
        p = r.parse_argv(
            ["claude.exe", "-n", "x", "--", "--model sonnet で --resume して"]
        )
        self.assertEqual(
            p, {"session_id": "", "name": "x", "flags": [], "print": False}
        )

    def test_resume_without_id(self):
        p = r.parse_argv(["claude.exe", "--resume", "--model", "opus"])
        self.assertEqual(p["session_id"], "")
        self.assertEqual(p["flags"], ["--model", "opus"])


class TestTranscript(unittest.TestCase):
    def test_last_prompt_fills_missing_user_text(self):
        """末尾に人の依頼が無いときは、last-prompt の記録で埋める。あれば人の依頼を優先。"""
        only_tools = [
            json.dumps({"type": "last-prompt", "lastPrompt": "記録された依頼"}),
            json.dumps(
                {
                    "type": "user",
                    "message": {"content": [{"type": "tool_result", "content": "x"}]},
                }
            ),
        ]
        self.assertEqual(
            r.parse_transcript_lines(only_tools).last_user, "記録された依頼"
        )
        with_human = only_tools + [
            json.dumps({"type": "user", "message": {"content": "人の依頼"}})
        ]
        self.assertEqual(r.parse_transcript_lines(with_human).last_user, "人の依頼")

    def test_parse(self):
        lines = [
            json.dumps({"type": "permission-mode", "permissionMode": "auto"}),
            json.dumps(
                {
                    "type": "user",
                    "cwd": "F:\\p",
                    "timestamp": "2026-10-05T11:00:00Z",
                    "message": {"role": "user", "content": "最初の依頼"},
                }
            ),
            json.dumps(
                {
                    "type": "assistant",
                    "timestamp": "2026-10-05T11:00:05Z",
                    "message": {"content": [{"type": "text", "text": "返答1"}]},
                }
            ),
            json.dumps(
                {
                    "type": "user",
                    "message": {"content": [{"type": "tool_result", "content": "x"}]},
                }
            ),
            json.dumps(
                {"type": "user", "isMeta": True, "message": {"content": "メタ"}}
            ),
            json.dumps({"type": "user", "message": {"content": "<system-reminder>x"}}),
            json.dumps({"type": "user", "message": {"content": "次の依頼"}}),
            json.dumps(
                {"type": "assistant", "message": {"content": [{"type": "tool_use"}]}}
            ),
            json.dumps({"type": "custom-title", "customTitle": "題名"}),
            json.dumps(
                {"type": "permission-mode", "permissionMode": "bypassPermissions"}
            ),
            "壊れた行",
        ]
        info = r.parse_transcript_lines(lines)
        self.assertEqual(info.title, "題名")
        self.assertEqual(info.cwd, "F:\\p")
        self.assertEqual(info.permission_mode, "bypassPermissions")
        self.assertEqual(info.last_user, "次の依頼")
        self.assertEqual(info.last_assistant, "返答1")

    def test_read_tail_of_large_file(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "F--p"))
            path = os.path.join(d, "F--p", f"{SID_A}.jsonl")
            pad = json.dumps({"type": "user", "message": {"content": "あ" * 1000}})
            with open(path, "w", encoding="utf-8") as f:
                for _ in range(int(r.TRANSCRIPT_TAIL_BYTES / 3000) + 50):
                    f.write(pad + "\n")
                f.write(
                    json.dumps({"type": "user", "message": {"content": "最後"}}) + "\n"
                )
            info = r.read_transcript(SID_A, d)
            self.assertEqual(info.path, path)
            self.assertEqual(info.last_user, "最後")
            self.assertIsNone(r.read_transcript(SID_B, d).path)


class TestTranscriptIndex(unittest.TestCase):
    """会話ログの場所の表（置き場を1回だけ走査し、ID ごとに glob しない）。"""

    def write(self, root, folder, name, mtime=None, text="{}\n"):
        os.makedirs(os.path.join(root, folder), exist_ok=True)
        path = os.path.join(root, folder, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def test_table_matches_glob(self):
        """表の引き方は今までの glob と同じ（新しい方・隠し・大小・無いもの）。"""
        with tempfile.TemporaryDirectory() as d:
            old = self.write(d, "F--a", f"{SID_A}.jsonl", mtime=1000)
            new = self.write(d, "F--b", f"{SID_A}.jsonl", mtime=2000)
            self.write(
                d, ".hidden", f"{SID_B}.jsonl"
            )  # glob の * は「.」始まりを見ない
            self.write(d, "F--c", f".{SID_C}.jsonl")
            self.write(d, "F--c", f"{SID_C}.txt")
            upper = self.write(d, "F--d", "ABCDEF00-0000-0000-0000-000000000000.jsonl")
            # 置き場の直下のファイル（フォルダでない）は見ない
            with open(os.path.join(d, f"{SID_B}.jsonl"), "w") as f:
                f.write("{}")
            table = r.scan_transcripts(d)
            self.assertEqual(table[SID_A], new)
            self.assertNotIn(SID_B, table)
            self.assertNotIn(SID_C, table)
            idx = r.TranscriptIndex()

            def norm(p):
                # glob は名前を引いた ID の綴りのまま返す（同じファイル）。大小は比べない
                return p and os.path.normcase(p)

            for sid in (SID_A, SID_B, SID_C, "abcdef00-0000-0000-0000-000000000000"):
                with self.subTest(sid=sid):
                    self.assertEqual(
                        norm(idx.find(sid, d)),
                        norm(r.find_transcript(sid, d)),
                        "glob と食い違う",
                    )
            self.assertEqual(idx.find("abcdef00-0000-0000-0000-000000000000", d), upper)
            self.assertNotEqual(old, new)

    def test_missing_dir_is_empty(self):
        with tempfile.TemporaryDirectory() as d:
            gone = os.path.join(d, "nai")
            self.assertEqual(r.scan_transcripts(gone), {})
            self.assertIsNone(r.TranscriptIndex().find(SID_A, gone))

    def test_scans_each_dir_once_and_keeps_dirs_apart(self):
        """置き場ごとに1回だけ走査し、置き場が違えば別の表を引く。"""
        with tempfile.TemporaryDirectory() as d:
            main = os.path.join(d, "main")
            trial = os.path.join(d, "trial")
            pa = self.write(main, "F--a", f"{SID_A}.jsonl")
            pb = self.write(trial, "F--b", f"{SID_B}.jsonl")
            calls = []

            def scan(p):
                calls.append(p)
                return r.scan_transcript_entries(p)

            idx = r.TranscriptIndex(scan)
            for _ in range(3):
                self.assertEqual(idx.find(SID_A, main), pa)
                self.assertIsNone(idx.find(SID_B, main))
                self.assertEqual(idx.find(SID_B, trial), pb)
            self.assertEqual(calls, [main, trial])
            # 表を作った後に書かれた会話ログは、作り直すまで見えない（読み込みごとに作り直す）
            pc = self.write(main, "F--c", f"{SID_C}.jsonl")
            self.assertIsNone(idx.find(SID_C, main))
            self.assertEqual(r.TranscriptIndex().find(SID_C, main), pc)

    def test_read_transcript_uses_index_without_glob(self):
        """表を渡せば glob を呼ばない。渡さなければ今までどおり glob で探す。"""
        with tempfile.TemporaryDirectory() as d:
            path = self.write(
                d,
                "F--a",
                f"{SID_A}.jsonl",
                text=json.dumps({"type": "user", "message": {"content": "依頼"}})
                + "\n",
            )
            idx = r.TranscriptIndex()
            with mock.patch.object(
                r.glob, "glob", side_effect=AssertionError("glob を呼んだ")
            ):
                info = r.read_transcript(SID_A, d, idx)
                self.assertEqual((info.path, info.last_user), (path, "依頼"))
                self.assertEqual(r.find_transcript(SID_A, d, idx), path)
                with self.assertRaises(AssertionError):
                    r.find_transcript(SID_A, d)  # 表を渡さなければ glob
            self.assertEqual(r.find_transcript(SID_A, d), path)

    def test_entries_have_mtime_and_size(self):
        """表の項目は (パス, 更新時刻, 大きさ)。読んだ結果の控えの鍵に使う。"""
        with tempfile.TemporaryDirectory() as d:
            path = self.write(d, "F--a", f"{SID_A}.jsonl", mtime=1234, text="abc\n")
            e = r.TranscriptIndex().entry(SID_A, d)
            self.assertEqual(e, (path, 1234.0, os.path.getsize(path)))

    def test_unreadable_entry_is_skipped_not_whole_table(self):
        """読めない項目（行き先の無いジャンクション等）が1つあっても、表は空にならない。"""
        with tempfile.TemporaryDirectory() as d:
            good = self.write(d, "F--a", f"{SID_A}.jsonl")
            self.write(d, "F--bad", f"{SID_B}.jsonl")
            real_scandir = os.scandir

            class BadDir:
                name = "F--bad"
                path = os.path.join(d, "F--bad")

                def is_dir(self):
                    raise PermissionError("試験: 読めない")

            def scandir(p):
                items = list(real_scandir(p))
                if os.path.normcase(str(p)) == os.path.normcase(d):
                    items = [x for x in items if x.name != "F--bad"] + [BadDir()]
                return iter(items)

            with mock.patch.object(r.os, "scandir", scandir):
                table = r.scan_transcripts(d)
            self.assertEqual(table, {SID_A: good})

            # 中のフォルダが読めないときも、そのフォルダだけ飛ばす
            def scandir2(p):
                if os.path.normcase(str(p)).endswith("f--bad"):
                    raise PermissionError("試験: 読めない")
                return real_scandir(p)

            with mock.patch.object(r.os, "scandir", scandir2):
                self.assertEqual(r.scan_transcripts(d), {SID_A: good})

    def test_cmd_list_scans_once(self):
        """list は全件を読むが、置き場の走査は1回だけ（ID ごとに glob しない）。"""
        cands = [
            r.Candidate(
                {"session_id": sid, "cwd": "F:\\nai", "name": ""},
                r.GROUP_ENDED,
                False,
            )
            for sid in (SID_A, SID_B, SID_C)
        ]
        ov = r.Overview(cands, None, None, set(), False, None)
        with tempfile.TemporaryDirectory() as d:
            self.write(d, "F--a", f"{SID_A}.jsonl")
            calls = []
            real = r.scan_transcript_entries

            def scan(p):
                calls.append(p)
                return real(p)

            with mock.patch.object(
                r, "gather_candidates", lambda: ov
            ), mock.patch.object(
                r, "record_projects_dir", lambda rec: d
            ), mock.patch.object(
                r, "scan_transcript_entries", scan
            ), mock.patch.object(
                r, "recently_launched_names", lambda now: set()
            ), mock.patch.object(
                r.glob, "glob", side_effect=AssertionError("glob を呼んだ")
            ), mock.patch(
                "sys.stdout", new_callable=io.StringIO
            ):
                self.assertEqual(r.cmd_list(), 0)
            self.assertEqual(calls, [d])


class TestLaunchCommand(unittest.TestCase):
    def rec(self, **kw):
        base = {
            "session_id": SID_A,
            "cwd": "F:\\work\\a",
            "name": "job",
            "name_source": "user",
            "flags": [],
        }
        base.update(kw)
        return base

    def test_resume_args_carry_permission(self):
        info = r.TranscriptInfo(permission_mode="bypassPermissions")
        self.assertEqual(
            r.resume_args(self.rec(), info),
            ["--resume", SID_A, "--permission-mode", "bypassPermissions", "--name=job"],
        )

    def test_name_starting_with_dash_is_one_arg(self):
        """「-」で始まる名前も引数と誤読されないよう、--name=名前 の1つにする。"""
        args = r.resume_args(self.rec(name="-scratch"), None)
        self.assertEqual(args[-1], "--name=-scratch")

    def test_taken_name_is_not_passed(self):
        """使用中の名前と重なるときは名前を付けない（同じ名前が2つ並ばないように）。"""
        self.assertEqual(
            r.resume_args(self.rec(), None, taken_names={"job"}), ["--resume", SID_A]
        )

    def test_resume_args_auto_not_passed(self):
        info = r.TranscriptInfo(permission_mode="auto")
        self.assertEqual(r.resume_args(self.rec(name=""), info), ["--resume", SID_A])

    def test_derived_name_not_passed(self):
        """自動で付いた名前（nameSource=derived）は渡さない。利用者が付けた名前だけ渡す。"""
        rec = self.rec(name="claude-session-resumer-04", name_source="derived")
        self.assertEqual(r.resume_args(rec, None), ["--resume", SID_A])

    def test_cmdline_flags_win(self):
        info = r.TranscriptInfo(permission_mode="plan")
        args = r.resume_args(self.rec(flags=["--dangerously-skip-permissions"]), info)
        self.assertIn("--dangerously-skip-permissions", args)
        self.assertNotIn("plan", args)

    def test_wt_command_tabs(self):
        pairs = [
            (self.rec(), r.TranscriptInfo(title="a;b")),
            (self.rec(session_id=SID_B, cwd="F:\\x y", name=""), None),
        ]
        items = [(rec, info, r.resume_args(rec, info)) for rec, info in pairs]
        cmd = r.build_wt_command("wt.exe", "claude.exe", items)
        self.assertEqual(cmd[:3], ["wt.exe", "-w", r.WT_WINDOW])
        self.assertEqual(cmd.count("new-tab"), 2)
        self.assertEqual(cmd.count(";"), 1)  # タブの区切りだけ
        self.assertIn("a；b", cmd)  # 題名の ; は全角に
        self.assertIn("F:\\x y", cmd)
        i = cmd.index("--resume", cmd.index(";"))
        self.assertEqual(cmd[i + 1], SID_B)

    def test_semicolon_goes_to_console(self):
        """; を含むフォルダ・名前は wt のタブにしない（実機でタブが開かなかった）。"""
        self.assertTrue(r.wt_safe(self.rec(), None))
        self.assertFalse(r.wt_safe(self.rec(cwd="F:\\x;y"), None))
        self.assertFalse(r.wt_safe(self.rec(name="a;b"), None))


class TestWindowsSession(unittest.TestCase):
    """元と同じ Windows セッション・同じ形で起こす。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = (
            r.LAUNCHED_PATH,
            r.subprocess.Popen,
            r.shutil.which,
            r.spawn_hidden,
            r.start_adopter,
            r.process_win_sessions,
        )
        r.LAUNCHED_PATH = os.path.join(self.tmp.name, "launched.json")
        self.popen, self.hidden, self.adopted = [], [], []
        self.here = 1
        r.subprocess.Popen = lambda cmd, **kw: self.popen.append(cmd)
        r.shutil.which = lambda name: "wt.exe" if name == "wt.exe" else None

        def fake_spawn_hidden(items, target, here):
            self.hidden.append((target, here, items))
            return [
                {"pid": 9000 + len(self.hidden) * 10 + i} for i in range(len(items))
            ]

        r.spawn_hidden = fake_spawn_hidden
        r.start_adopter = lambda pids: self.adopted.extend(pids)
        r.process_win_sessions = lambda: {os.getpid(): self.here}
        # managed の記録を管理のものとして扱うのは、連携アプリが有効なときだけ
        enable_companion(self, self.tmp.name)

    def tearDown(self):
        (
            r.LAUNCHED_PATH,
            r.subprocess.Popen,
            r.shutil.which,
            r.spawn_hidden,
            r.start_adopter,
            r.process_win_sessions,
        ) = self.saved
        self.tmp.cleanup()

    def item(self, sid, win, managed=False, name=""):
        rec = {
            "session_id": sid,
            "cwd": "F:\\w",
            "name": name,
            "name_source": "user",
            "flags": [],
            "win_session": win,
            "managed": managed,
        }
        return (rec, None)

    def targets(self):
        return {t: [i["argv"] for i in items] for t, _, items in self.hidden}

    def test_background_goes_hidden_desktop_and_desktop_to_terminal(self):
        """裏（0）で動いていたものは、デスクトップからは窓なし（1）で起こす。

        普通の権限ではセッション0の S4U タスクを登録できない（2026-10-10 実測）。
        ログオフしない使い方なので違いは無い（ユーザー判断）。
        """
        res = r.launch(
            [self.item(SID_A, 1), self.item(SID_B, 0, managed=True)],
            running_ids=set(),
            running_names=set(),
        )
        self.assertEqual(set(res.launched), {SID_A, SID_B})
        self.assertEqual(
            len(self.popen), 1
        )  # Windows Terminal は1回（人が使っていた分）
        self.assertIn(SID_A, self.popen[0])
        self.assertNotIn(SID_B, self.popen[0])
        self.assertEqual(list(self.targets()), ["1"])  # セッション0へは行かない
        self.assertIn(SID_B, self.targets()["1"][0])
        self.assertEqual(len(self.adopted), 1)  # 管理されていたものは台帳へ戻す
        self.assertEqual(res.hidden, 1)
        self.assertIn("claude.ai", res.message)

    def test_managed_is_plain_terminal_when_companion_disabled(self):
        """連携アプリが無効なら、記録が managed でもタブで開き、台帳へは戻さない。"""
        missing = os.path.join(self.tmp.name, "none", "config.json")
        with mock.patch.dict(os.environ, {"CLAUDE_RESUMER_CONFIG": missing}):
            rec, _ = self.item(SID_A, 1, managed=True)
            self.assertFalse(r.companion_managed(rec))
            self.assertEqual(r.launch_how(rec), r.HOW_TERMINAL)
            res = r.launch(
                [self.item(SID_A, 1, managed=True)],
                running_ids=set(),
                running_names=set(),
            )
        self.assertEqual(res.launched, [SID_A])
        self.assertEqual(len(self.popen), 1)
        self.assertEqual(self.hidden, [])
        self.assertEqual(self.adopted, [])

    def test_managed_desktop_session_is_hidden_and_adopted(self):
        """連携アプリが画面（1）に起こしていたものは、隠して起こし台帳へ戻す。

        （6回目の評価: Windows Terminal で開くと親が残り、台帳へ戻せず管理から外れていた）
        """
        res = r.launch(
            [self.item(SID_A, 1, managed=True)], running_ids=set(), running_names=set()
        )
        self.assertEqual(self.popen, [])  # Windows Terminal では開かない
        self.assertEqual(list(self.targets()), ["1"])
        self.assertEqual(self.hidden[0][1], 1)  # 同じセッションなので直接（here=1）
        self.assertEqual(len(self.adopted), 1)
        self.assertEqual(res.hidden, 1)

    def test_terminal_sessions_refused_from_session0(self):
        """裏（0）から復元するとき、人が使っていた画面（1）のものは開かずに理由を返す。

        （6回目の評価: セッション0の見えない Windows Terminal に開いてしまっていた）
        """
        self.here = 0
        res = r.launch(
            [self.item(SID_A, 1), self.item(SID_B, 0)],
            running_ids=set(),
            running_names=set(),
        )
        self.assertEqual(self.popen, [])
        self.assertEqual(res.launched, [SID_B])
        self.assertIn("画面（デスクトップ）から開いてください", res.message)

    def test_timeout_marks_recently_launched(self):
        """時間切れ（遅れて起きているかもしれない）のときは、二重に起こさないよう記録する。"""

        def timeout(items, target, here):
            raise r.LaunchError("時間切れ", maybe_started=True)

        r.spawn_hidden = timeout
        res = r.launch([self.item(SID_B, 0)], running_ids=set(), running_names=set())
        self.assertEqual(res.launched, [])
        self.assertIn(SID_B, r.recently_launched(time.time()))
        # 失敗ではなく「確認中」として返す（7回目の評価）
        self.assertEqual(res.pending, [SID_B])
        self.assertIn("再読み込み", res.message)

    def test_hidden_guidance_comes_first_on_its_own_line(self):
        """画面を出さずに再開したものの案内は先頭の行に出す（長い1行の末尾で見切れないように）。"""
        res = r.launch(
            [self.item(SID_A, 1), self.item(SID_B, 0)],
            running_ids=set(),
            running_names=set(),
        )
        first = res.message.splitlines()[0]
        self.assertIn("claude.ai", first)
        self.assertIn("窓なし（1）", first)

    def test_plan_args_matches_what_launch_does(self):
        """画面の「名前なしで開く」の判定と、実際の起動の判定が同じ（7回目の評価）。"""
        items = [self.item(SID_A, 1, name="x"), self.item(SID_B, 1, name="x")]
        plan = r.plan_args(items, set())
        self.assertEqual([r._name_in(a) for a in plan], ["x", ""])
        r.launch(items, running_ids=set(), running_names=set())
        self.assertEqual(self.popen[0].count("--name=x"), 1)

    def test_unknown_session_goes_to_desktop(self):
        """セッション番号の記録が無い古い記録は、デスクトップの Windows Terminal で開く。"""
        r.launch([self.item(SID_A, None)], running_ids=set(), running_names=set())
        self.assertEqual(len(self.popen), 1)
        self.assertEqual(self.hidden, [])

    def test_same_name_in_one_batch_is_given_once(self):
        """同じ一括の中で名前が重なったら、2件目には名前を付けない。"""
        r.launch(
            [self.item(SID_A, 1, name="x"), self.item(SID_B, 1, name="x")],
            running_ids=set(),
            running_names=set(),
        )
        self.assertEqual(self.popen[0].count("--name=x"), 1)

    def test_failed_launch_is_forgotten(self):
        """起こせなかったもの（起きていない）は「直前に開いた」から外し、すぐ開き直せる。"""

        def fail(items, target, here):
            raise r.LaunchError("登録に失敗", maybe_started=False)

        r.spawn_hidden = fail
        res = r.launch([self.item(SID_B, 0)], running_ids=set(), running_names=set())
        self.assertEqual(res.launched, [])
        self.assertNotIn(SID_B, r.recently_launched(time.time()))
        self.assertTrue(res.errors)  # 失敗の理由だけを別に返す（画面のダイアログ用）

    def test_background_never_tries_session0_from_desktop(self):
        """デスクトップからは、断られると分かっているセッション0のタスクを試さない。"""
        calls = []

        def spawn(items, target, here):
            calls.append((target, len(items)))
            return [{"pid": 7000 + i} for i in range(len(items))]

        r.spawn_hidden = spawn
        res = r.launch(
            [self.item(SID_A, 0, managed=True), self.item(SID_B, 0)],
            running_ids=set(),
            running_names=set(),
        )
        self.assertEqual(calls, [("1", 2)])
        self.assertEqual(sorted(res.launched), sorted([SID_A, SID_B]))
        self.assertEqual(res.errors, [])
        self.assertEqual(self.adopted, [7000])  # 管理だったものは台帳へ戻す

    def test_session0_failure_from_session0_stays_error(self):
        """セッション0から起こしていて失敗したときは、読み替えずに失敗として返す。"""
        self.here = 0
        r.process_win_sessions = lambda: {os.getpid(): 0}

        def fail(items, target, here):
            raise r.LaunchError("登録に失敗")

        r.spawn_hidden = fail
        res = r.launch([self.item(SID_B, 0)], running_ids=set(), running_names=set())
        self.assertEqual(res.launched, [])
        self.assertEqual(set(res.failures), {SID_B})

    def test_logon_task_xml(self):
        """常駐はログオンと同時に、自分のユーザー・普通の権限で起こす（スタートアップは遅れる）。"""
        xml = r.build_logon_task_xml(
            "PC\\u", "C:\\py\\pythonw.exe", '"a b.py" daemon', "C:\\w"
        )
        self.assertIn(
            "<LogonTrigger><Enabled>true</Enabled><UserId>PC\\u</UserId>", xml
        )
        self.assertIn("<LogonType>InteractiveToken</LogonType>", xml)
        self.assertIn("<RunLevel>LeastPrivilege</RunLevel>", xml)
        self.assertIn("<Arguments>&quot;a b.py&quot; daemon</Arguments>", xml)
        self.assertIn("<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>", xml)
        self.assertNotIn("S4U", xml)

    def test_recently_launched_name_is_taken(self):
        """直前に開いた名前は、まだ実行中に見えなくても使用中とみなす（8回目の評価）。"""
        r.launch(
            [self.item(SID_A, 1, name="x")], running_ids=set(), running_names=set()
        )
        r.launch(
            [self.item(SID_B, 1, name="x")], running_ids=set(), running_names=set()
        )
        self.assertIn("--name=x", self.popen[0])
        self.assertNotIn("--name=x", self.popen[1])

    def test_launcher_failing_after_spawn_is_pending(self):
        """起動役が起こしたあとで報告を書けなかった（終了コード3）なら、確認中にする。"""
        r.spawn_hidden = self.saved[3]
        saved = (r.DATA_DIR, r.subprocess.run)
        r.DATA_DIR = self.tmp.name
        r.subprocess.run = lambda *a, **k: r.subprocess.CompletedProcess(a, 3)
        try:
            with self.assertRaises(r.LaunchError) as cm:
                r.spawn_hidden([{"argv": ["x"], "cwd": "F:\\w"}], "1", 1)
            self.assertTrue(cm.exception.maybe_started)
            r.subprocess.run = lambda *a, **k: r.subprocess.CompletedProcess(a, 1)
            with self.assertRaises(r.LaunchError) as cm:
                r.spawn_hidden([{"argv": ["x"], "cwd": "F:\\w"}], "1", 1)
            self.assertFalse(cm.exception.maybe_started)
        finally:
            r.DATA_DIR, r.subprocess.run = saved

    def test_task_launcher_returns_3_when_report_fails(self):
        """task_launcher は、報告を書けなかったとき 3 を返す（起こす前の失敗 2 と分ける）。"""
        import task_launcher as tl

        req = os.path.join(self.tmp.name, "req.json")
        bad = os.path.join(self.tmp.name, "no-such-dir", "resp.json")
        with open(req, "w", encoding="utf-8") as f:
            json.dump({"items": [], "response": bad}, f)
        saved = sys.argv
        sys.argv = ["task_launcher.py", req]
        try:
            self.assertEqual(tl.main(), 3)
        finally:
            sys.argv = saved

    def test_forget_keeps_records_written_later_by_others(self):
        """開けなかったものを外すとき、起動の途中で別の画面が書いた記録は消さない。"""
        t0 = time.time()
        r.remember_launched([SID_A], t0)
        r.remember_launched([SID_C], t0 + 20, {SID_C: "w"})  # 別の画面があとで開いた
        r.forget_launched([SID_A])
        self.assertEqual(r.recently_launched(t0 + 30), {SID_C})
        self.assertEqual(r.recently_launched_names(t0 + 30), {"w"})

    def test_unexpected_error_forgets_unlaunched(self):
        """想定外の例外で抜けても、起こしていないものは「直前に開いた」に残さない。"""

        def boom(items, target, here):
            raise RuntimeError("想定外")

        r.spawn_hidden = boom
        with self.assertRaises(RuntimeError):
            r.launch([self.item(SID_B, 0)], running_ids=set(), running_names=set())
        self.assertNotIn(SID_B, r.recently_launched(time.time()))

    def test_pending_is_remembered_from_the_end(self):
        """起動に時間がかかっても、確認中のものは終わった時刻から2分間守る。"""
        clock = [100_000.0]
        real_time = r.time.time
        r.time.time = lambda: clock[0]

        def slow_timeout(items, target, here):
            clock[0] += 150  # 2分より長くかかった
            raise r.LaunchError("時間切れ", maybe_started=True)

        r.spawn_hidden = slow_timeout
        try:
            r.launch([self.item(SID_B, 0)], running_ids=set(), running_names=set())
            self.assertIn(SID_B, r.recently_launched(clock[0] + 10))
        finally:
            r.time.time = real_time

    def test_failures_name_the_rows(self):
        """開けなかった行ごとに理由を返す（画面でどの行かを示すため）。"""

        def fail(items, target, here):
            raise r.LaunchError("登録に失敗")

        r.spawn_hidden = fail
        res = r.launch(
            [self.item(SID_A, 1), self.item(SID_B, 0, name="job")],
            running_ids=set(),
            running_names=set(),
        )
        self.assertEqual(res.launched, [SID_A])
        self.assertEqual(set(res.failures), {SID_B})
        self.assertIn("job", res.errors[0])

    def test_wrong_session_is_pending(self):
        """起動役が別のセッションで起こしてしまったときは、開き直さないよう確認中にする。"""
        r.spawn_hidden = self.saved[3]
        saved = (r.DATA_DIR, r.subprocess.run)
        r.DATA_DIR = self.tmp.name

        def run_and_report(cmd, **kw):
            with open(cmd[-1], encoding="utf-8") as f:
                req = json.load(f)
            with open(req["response"], "w", encoding="utf-8") as f:
                json.dump({"win_session": 0, "results": [{"pid": 1}]}, f)
            return r.subprocess.CompletedProcess(cmd, 0)

        r.subprocess.run = run_and_report
        try:
            with self.assertRaises(r.LaunchError) as cm:
                r.spawn_hidden([{"argv": ["x"], "cwd": "F:\\w"}], "1", 1)
            self.assertTrue(cm.exception.maybe_started)
        finally:
            r.DATA_DIR, r.subprocess.run = saved

    def test_adopt_even_if_later_step_fails(self):
        """起こした管理のものは、あとの段で想定外の例外が出ても台帳へ戻す。"""
        calls = []

        def spawn(items, target, here):
            calls.append(target)
            # 1件目は起きた。2件目の結果が壊れていて、処理の途中で想定外の例外になる
            return [{"pid": 4321}, 5]

        r.spawn_hidden = spawn
        with self.assertRaises(TypeError):
            r.launch(
                [self.item(SID_A, 0, managed=True), self.item(SID_B, 1, managed=True)],
                running_ids=set(),
                running_names=set(),
            )
        self.assertEqual(calls, ["1"])
        self.assertEqual(self.adopted, [4321])
        # 起こしたものは「直前に開いた」に残し、起こしていないものは外す
        recent = r.recently_launched(time.time())
        self.assertIn(SID_A, recent)
        self.assertNotIn(SID_B, recent)

    def test_result_has_names_actually_passed(self):
        """起動の結果に、実際に渡した名前を持たせる（画面が予測ではなく実際で決める）。"""
        res = r.launch(
            [self.item(SID_A, 1, name="x"), self.item(SID_B, 1, name="x")],
            running_ids=set(),
            running_names=set(),
        )
        self.assertEqual(res.names, {SID_A: "x", SID_B: ""})

    def test_task_xml(self):
        xml0 = r.build_task_xml("0", "PC\\user", "C:\\p\\pythonw.exe", '"a b" "c&d"')
        self.assertIn("<LogonType>S4U</LogonType>", xml0)
        self.assertIn("PC\\user", xml0)
        self.assertIn("&quot;c&amp;d&quot;", xml0)
        xml1 = r.build_task_xml("1", "PC\\user", "x", "y")
        self.assertIn("<LogonType>InteractiveToken</LogonType>", xml1)

    def test_companion_registry_tolerates_broken_entries(self):
        """連携アプリの台帳が壊れていても、記録全体を止めない。"""
        reg = os.path.join(self.tmp.name, "reg.json")
        cfg = os.path.join(self.tmp.name, "config.json")
        with open(cfg, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "companion": {
                        "settings": os.path.join(self.tmp.name, "settings.json"),
                        "registry": reg,
                    }
                },
                f,
            )
        with mock.patch.dict(os.environ, {"CLAUDE_RESUMER_CONFIG": cfg}):
            with open(reg, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "1": {"create_time": "壊れ"},
                        "2": {"create_time": None},
                        "3": {"create_time": 100.5},
                        "x": [],
                    },
                    f,
                )
            procs = {
                1: r.ClaudeProc(1, 100.0, None, None),
                2: r.ClaudeProc(2, 100.0, None, None),
                3: r.ClaudeProc(3, 100.0, None, None),
            }
            self.assertEqual(r.companion_managed_pids(procs), {3})

    def test_win_sessions_of_real_processes(self):
        """実機: 全プロセスのセッション番号が取れ、自分のものも入っている。"""
        real_process_win_sessions = self.saved[5]
        sessions = real_process_win_sessions()
        self.assertIn(os.getpid(), sessions)
        self.assertIn(sessions[os.getpid()], (0, 1, 2, 3))


DEV = r"F:\Work\develop\developing"
# 試験用の連携アプリの設定（連携アプリは未設定の置き場を使わない）
SAMPLE_COMPANION_SETTINGS = {
    "developing_dir": DEV,
    "working_dir": r"F:\Work\develop\working",
}


def enable_companion(test: unittest.TestCase, folder: str) -> None:
    """試験の間だけ連携アプリを有効にする（一時の config.json に settings と registry を書く）。

    settings・registry のファイルは作らない（置き場が無いので連携アプリ経由の経路にはならず、
    managed の記録を「連携アプリが管理していたもの」として扱うことだけが有効になる）。
    """
    cfg = write_companion_config(
        folder,
        {
            "settings": os.path.join(folder, "companion-settings.json"),
            "registry": os.path.join(folder, "companion-launched.json"),
        },
    )
    env = mock.patch.dict(os.environ, {"CLAUDE_RESUMER_CONFIG": cfg})
    env.start()
    test.addCleanup(env.stop)


def write_companion_config(folder: str, companion) -> str:
    """一時フォルダに常駐の設定ファイル（config.json）を書き、そのパスを返す。"""
    path = os.path.join(folder, "config.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"companion": companion}, f)
    return path


class TestRestoreNotice(unittest.TestCase):
    """復元後の知らせ（companion.after_restore_message）を起こしたセッションへ送る。

    本物の設定・連携アプリには触れない（一時の config.json・_companion_call の差し替え）。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.write(
            {"settings": os.path.join(self.tmp.name, "s.json")}, "再起動しました"
        )
        for name, value in (
            ("NOTIFY_POLL_SEC", 0),
            ("NOTIFY_WAIT_SEC", 5),
            ("current_logon", lambda: r.LogonInfo("t", time.time() - 60)),
        ):
            patch = mock.patch.object(r, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        alive = mock.patch.object(r.psutil, "pid_exists", lambda pid: pid != 999)
        alive.start()
        self.addCleanup(alive.stop)
        self.popen = []
        pop = mock.patch.object(
            r.subprocess, "Popen", lambda cmd, **kw: self.popen.append(cmd)
        )
        pop.start()
        self.addCleanup(pop.stop)
        self.calls = []
        self.replies = {}  # pid -> 応答の列（尽きたら成功）

        def fake_call(method, path, body, timeout):
            pid = int(path.split("/")[3])
            self.calls.append((pid, body))
            queue = self.replies.get(pid) or []
            return queue.pop(0) if queue else (200, {"ok": True})

        call = mock.patch.object(r, "_companion_call", fake_call)
        call.start()
        self.addCleanup(call.stop)

    def write(self, companion, message=None):
        if message is not None:
            companion = dict(companion, after_restore_message=message)
        cfg = write_companion_config(self.tmp.name, companion)
        env = mock.patch.dict(os.environ, {"CLAUDE_RESUMER_CONFIG": cfg})
        env.start()
        self.addCleanup(env.stop)

    def test_message_needs_companion_and_text(self):
        """文面は連携アプリが有効で、空白だけでないときだけ使う。"""
        self.assertEqual(r.after_restore_message(), "再起動しました")
        self.write({"settings": os.path.join(self.tmp.name, "s.json")}, "  ")
        self.assertEqual(r.after_restore_message(), "")
        self.write({}, "再起動しました")
        self.assertEqual(r.after_restore_message(), "")

    def test_non_text_message_is_warned(self):
        """文字以外の文面は送らず、設定の誤りとしてログに警告を残す。"""
        self.write({"settings": os.path.join(self.tmp.name, "s.json")}, 123)
        with self.assertLogs(r.log, "WARNING") as logs:
            self.assertEqual(r.after_restore_message(), "")
        self.assertIn("文字ではない", logs.output[0])

    def test_starter_survives_launch_failure(self):
        """係を起動できなくても例外を外へ出さず、ログに残す（画面を巻き込まない）。"""

        def fail(cmd, **kw):
            raise OSError("起動できない")

        with mock.patch.object(r.subprocess, "Popen", fail):
            with self.assertLogs(r.log, "ERROR") as logs:
                r.start_notifier([11])
        self.assertIn("起動できませんでした", logs.output[0])

    def test_starter_runs_only_right_after_logon(self):
        """ログオン直後の復元だけ係を起こす。文面が無ければ起こさない。"""
        r.start_notifier([11, 12])
        self.assertEqual(len(self.popen), 1)
        self.assertEqual(self.popen[0][-3:], ["notify", "11", "12"])
        with mock.patch.object(
            r, "current_logon", lambda: r.LogonInfo("t", time.time() - 2 * 3600)
        ):
            r.start_notifier([11])
        self.assertEqual(len(self.popen), 1)
        self.write({"settings": os.path.join(self.tmp.name, "s.json")})
        r.start_notifier([11])
        self.assertEqual(len(self.popen), 1)

    def test_sends_once_and_retries_until_ready(self):
        """取り込み前（403）・作業中（409）・応答なしはやり直し、届いたら1回で終える。"""
        self.replies = {
            11: [(403, {"error": "管理外"}), (409, {"error": "作業中"})],
            12: [(None, {"error": "<urlopen error [WinError 10061] 接続を拒否>"})],
            # claude が自分の記録を書く前（取り込み前の隠れた起動）は打つ前に 400 で断られる
            13: [(400, {"error": "稼働中のセッションが見つかりません: pid=13"})],
        }
        self.assertEqual(r.cmd_notify([11, 12, 11, 13]), 0)
        self.assertEqual([p for p, _ in self.calls].count(11), 3)
        self.assertEqual([p for p, _ in self.calls].count(12), 2)
        self.assertEqual([p for p, _ in self.calls].count(13), 2)
        self.assertEqual(
            self.calls[0][1], {"text": "再起動しました", "wait_idle_sec": 0}
        )

    def test_does_not_resend_when_delivery_unknown(self):
        """送信の途中の失敗・時間切れは届いた恐れがあるのでやり直さない。終わった宛先は外す。"""
        self.replies = {
            11: [(400, {"error": "会話記録に載ったか確かめられません"})],
            12: [(None, {"error": "timed out"})],
            13: [(None, {"error": "Remote end closed connection without response"})],
        }
        r.cmd_notify([11, 12, 13, 999])
        self.assertEqual([p for p, _ in self.calls], [11, 12, 13])


class TestCompanionConfig(unittest.TestCase):
    """常駐自身の設定（config.json）で連携アプリを有効にする読み方。

    本物の設定は読まない（CLAUDE_RESUMER_CONFIG を一時フォルダへ向ける）。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = os.path.join(self.tmp.name, "config.json")
        env = mock.patch.dict(os.environ, {"CLAUDE_RESUMER_CONFIG": self.cfg})
        env.start()
        self.addCleanup(env.stop)
        # 「1回だけ知らせる」の記憶を試験ごとに空にする
        r._config_notes.clear()
        self.addCleanup(r._config_notes.clear)
        self.procs = {3: r.ClaudeProc(3, 100.0, None, None)}

    def write(self, text: str) -> None:
        with open(self.cfg, "w", encoding="utf-8") as f:
            f.write(text)

    def write_json(self, data) -> None:
        self.write(json.dumps(data))

    def test_missing_config_disables_without_warning(self):
        """config.json が無ければ連携は無効。警告は出さず、info を1回だけ出す。"""
        with self.assertLogs(r.log, "INFO") as logs:
            for _ in range(3):
                self.assertFalse(r.companion_enabled())
                self.assertEqual(r.companion_roots(), {})
                self.assertEqual(r.companion_managed_pids(self.procs), set())
                self.assertIsNone(r.companion_project_key(DEV + r"\a"))
        self.assertFalse([m for m in logs.output if m.startswith("WARNING")])
        self.assertEqual(
            len([m for m in logs.output if "連携アプリは設定されていません" in m]), 1
        )
        # 経路も従来の開き方になる（主スイッチが入っていても）
        with mock.patch.object(r, "USE_COMPANION_RESUME", True):
            self.assertIsNone(r.web_route_key({"session_id": "x", "cwd": DEV + r"\a"}))
        self.assertEqual(r.companion_url(), "http://127.0.0.1:5002")

    def test_url_without_scheme_warns_once(self):
        """url を http:// なしで書いたら警告を1回だけ出す（http:// で始まれば出さない）。"""
        settings = os.path.join(self.tmp.name, "s.json")
        self.write_json({"companion": {"settings": settings, "url": "127.0.0.1:5002"}})
        with self.assertLogs(r.log, "WARNING") as logs:
            for _ in range(3):
                r.companion_config()
        self.assertEqual(len(logs.output), 1)
        self.assertIn("http://", logs.output[0])
        r._config_notes.clear()
        self.write_json(
            {"companion": {"settings": settings, "url": "http://127.0.0.1:5002"}}
        )
        with self.assertNoLogs(r.log, "WARNING"):
            r.companion_config()

    def test_empty_or_odd_companion_is_disabled(self):
        """companion が無い・settings が空・文字列でないときは無効（警告なし）。"""
        for data in (
            {},
            {"companion": None},
            {"companion": {"settings": ""}},
            {"companion": {"settings": "   "}},
            {"companion": {"settings": 5, "registry": "x"}},
        ):
            self.write_json(data)
            with self.assertNoLogs(r.log, "WARNING"):
                self.assertFalse(r.companion_enabled(), data)

    def test_settings_only_enables_and_registry_is_optional(self):
        """settings だけで有効。registry が無ければ管理中の pid は空集合。url は settings の port。"""
        settings = os.path.join(self.tmp.name, "settings.json")
        with open(settings, "w", encoding="utf-8") as f:
            json.dump({"port": 5123, "developing_dir": DEV}, f)
        self.write_json({"companion": {"settings": settings}})
        with self.assertLogs(r.log, "INFO") as logs:
            self.assertTrue(r.companion_enabled())
            self.assertEqual(r.companion_managed_pids(self.procs), set())
        self.assertEqual(
            len([m for m in logs.output if "companion.registry" in m]), 1, logs.output
        )
        self.assertEqual(r.companion_url(), "http://127.0.0.1:5123")
        self.assertEqual(r.companion_project_key(DEV + r"\a"), "developing/a")
        # settings が指すファイルが無くても有効のまま（置き場が無いので経路は従来になる）
        self.write_json({"companion": {"settings": settings + ".none"}})
        self.assertTrue(r.companion_enabled())
        self.assertEqual(r.companion_roots(), {})
        self.assertEqual(r.companion_url(), "http://127.0.0.1:5002")

    def test_url_and_registry_from_config(self):
        """url があればそれを使う（末尾の / は外す）。registry の台帳から管理中の pid を読む。"""
        reg = os.path.join(self.tmp.name, "reg.json")
        with open(reg, "w", encoding="utf-8") as f:
            json.dump({"3": {"create_time": 100.0}}, f)
        self.write_json(
            {
                "companion": {
                    "settings": os.path.join(self.tmp.name, "settings.json"),
                    "registry": reg,
                    "url": "http://127.0.0.1:6001/",
                }
            }
        )
        self.assertEqual(r.companion_url(), "http://127.0.0.1:6001")
        self.assertEqual(r.companion_managed_pids(self.procs), {3})

    def test_registry_is_ignored_when_disabled(self):
        """settings が無ければ、registry があっても台帳は読まない（連携ごと無効）。"""
        reg = os.path.join(self.tmp.name, "reg.json")
        with open(reg, "w", encoding="utf-8") as f:
            json.dump({"3": {"create_time": 100.0}}, f)
        self.write_json({"companion": {"registry": reg}})
        self.assertEqual(r.companion_managed_pids(self.procs), set())

    def test_paths_expand_home_and_env(self):
        """settings・registry の ~ と環境変数を展開して絶対パスにする。"""
        with mock.patch.dict(os.environ, {"RESUMER_TEST_CFG": self.tmp.name}):
            self.write_json(
                {
                    "companion": {
                        "settings": r"%RESUMER_TEST_CFG%\s.json",
                        "registry": r"~\reg.json",
                    }
                }
            )
            conf = r.companion_config()
        self.assertEqual(conf["settings"], os.path.join(self.tmp.name, "s.json"))
        self.assertEqual(
            conf["registry"], os.path.join(os.path.expanduser("~"), "reg.json")
        )

    def test_broken_config_warns_once_and_disables(self):
        """JSON として壊れた config.json は無効にし、警告は1回だけ出す。"""
        self.write("{壊れた")
        with self.assertLogs(r.log, "WARNING") as logs:
            for _ in range(3):
                self.assertFalse(r.companion_enabled())
                self.assertEqual(r.companion_managed_pids(self.procs), set())
        warnings = [m for m in logs.output if m.startswith("WARNING")]
        self.assertEqual(len(warnings), 1, logs.output)
        self.assertIn("壊れている", warnings[0])
        # JSON のオブジェクトでないものも同じ扱い
        r._config_notes.clear()
        self.write("[1, 2]")
        with self.assertLogs(r.log, "WARNING"):
            self.assertFalse(r.companion_enabled())

    def test_bom_config_is_read(self):
        """メモ帳で保存した BOM 付きの UTF-8 も読める。"""
        with open(self.cfg, "w", encoding="utf-8-sig") as f:
            json.dump({"companion": {"settings": r"C:\x\settings.json"}}, f)
        self.assertTrue(r.companion_enabled())

    def test_config_path_follows_env(self):
        """CLAUDE_RESUMER_CONFIG があればそのパス、無ければ記録の置き場の config.json。"""
        self.assertEqual(r.config_path(), self.cfg)
        with mock.patch.dict(os.environ, {}):
            os.environ.pop("CLAUDE_RESUMER_CONFIG", None)
            self.assertEqual(r.config_path(), r.CONFIG_PATH)
        self.assertEqual(r.CONFIG_PATH, os.path.join(r.DATA_DIR, "config.json"))


class TestCompanionAdopt(unittest.TestCase):
    """台帳へ取り込む係（cmd_adopt）は、連携アプリが無効なら何も呼ばない。"""

    def test_adopt_does_nothing_when_disabled(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        missing = os.path.join(tmp.name, "none", "config.json")
        with mock.patch.dict(
            os.environ, {"CLAUDE_RESUMER_CONFIG": missing}
        ), mock.patch.object(
            r.urllib.request,
            "urlopen",
            side_effect=AssertionError("連携アプリを呼んではいけない"),
        ), mock.patch.object(
            r, "_registered", side_effect=AssertionError("待ってはいけない")
        ):
            self.assertEqual(r.cmd_adopt([1234, 5678]), 0)


class TestTrialRolesImport(unittest.TestCase):
    """別口座の作業場のモジュールが無い・壊れているときの読み込み（_import_trial_roles）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        sys.path.insert(0, self.tmp.name)
        self.addCleanup(sys.path.remove, self.tmp.name)

    def module(self, name: str, body: str) -> str:
        with open(
            os.path.join(self.tmp.name, name + ".py"), "w", encoding="utf-8"
        ) as f:
            f.write(body)
        self.addCleanup(sys.modules.pop, name, None)
        # 新しく書いたファイルを見つけられるよう、読み込みの記憶を捨てる
        importlib.invalidate_caches()
        return name

    def test_missing_module_is_silent(self):
        """モジュールそのものが無いときは None で、警告の文も警告のログも出さない。"""
        with self.assertNoLogs(r.log, "WARNING"):
            mod, err = r._import_trial_roles("resumer_test_no_such_trial_roles")
        self.assertIsNone(mod)
        self.assertEqual(err, "")

    def test_broken_module_reports(self):
        """読み込み中に壊れている・中の依存が無いときは None と警告の文を返す。"""
        name = self.module("resumer_test_broken_roles", "raise RuntimeError('壊れ')\n")
        mod, err = r._import_trial_roles(name)
        self.assertIsNone(mod)
        self.assertIn("壊れ", err)
        name = self.module(
            "resumer_test_dep_roles", "import resumer_test_no_such_dependency\n"
        )
        mod, err = r._import_trial_roles(name)
        self.assertIsNone(mod)
        self.assertIn("resumer_test_no_such_dependency", err)

    def test_present_module_is_loaded(self):
        """あれば読み込む（警告の文は空）。"""
        name = self.module("resumer_test_ok_roles", "VALUE = 1\n")
        mod, err = r._import_trial_roles(name)
        self.assertEqual(mod.VALUE, 1)
        self.assertEqual(err, "")


class TestCompanionResume(unittest.TestCase):
    """連携アプリが設定で有効なら、復旧を連携アプリの POST /api/sessions（resume）経由にする。

    連携アプリへの呼び出し（_companion_call）は差し替え、本物には送らない。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = (
            r.LAUNCHED_PATH,
            r.subprocess.Popen,
            r.shutil.which,
            r.spawn_hidden,
            r.start_adopter,
            r.process_win_sessions,
            r._companion_call,
            r.USE_COMPANION_RESUME,
            r.COMPANION_WAIT_SEC,
            r.COMPANION_POLL_SEC,
            r.COMPANION_QUICK_WAIT_SEC,
            r.current_live,
            r.current_logon,
        )
        r.LAUNCHED_PATH = os.path.join(self.tmp.name, "launched.json")
        # 連携アプリの本物の設定は読まない（一時の config.json から試験用の設定を指す）
        self.settings_path = os.path.join(self.tmp.name, "settings.json")
        cfg = write_companion_config(self.tmp.name, {"settings": self.settings_path})
        env = mock.patch.dict(os.environ, {"CLAUDE_RESUMER_CONFIG": cfg})
        env.start()
        self.addCleanup(env.stop)
        self.write_settings(SAMPLE_COMPANION_SETTINGS)
        r.USE_COMPANION_RESUME = True
        r.COMPANION_QUICK_WAIT_SEC = 0
        self.live_now = []  # 従来へ戻す直前に取り直す「いま動いているもの」
        r.current_live = lambda conf: list(self.live_now)
        r.current_logon = lambda: r.LogonInfo("test:now", time.time() - 3600)
        r.COMPANION_WAIT_SEC = 0
        r.COMPANION_POLL_SEC = 0
        self.popen, self.hidden, self.adopted, self.posts = [], [], [], []
        r.subprocess.Popen = lambda cmd, **kw: self.popen.append(cmd)
        r.shutil.which = lambda name: "wt.exe" if name == "wt.exe" else None

        def fake_spawn_hidden(items, target, here):
            self.hidden.append((target, items))
            return [{"pid": 9000 + i} for i in range(len(items))]

        r.spawn_hidden = fake_spawn_hidden
        r.start_adopter = lambda pids: self.adopted.extend(pids)
        r.process_win_sessions = lambda: {os.getpid(): 1}
        # 既定: 連携アプリは応答し、resume を受けて起こす
        self.reply = {}  # sessionId -> (状態コード, 応答)

        def fake_call(method, path, body, timeout):
            if method == "GET":
                return 400, {"ok": False}
            self.posts.append(body)
            return self.reply.get(
                body["resume"], (200, {"ok": True, "session": {"pid": 4242}})
            )

        r._companion_call = fake_call

    def tearDown(self):
        (
            r.LAUNCHED_PATH,
            r.subprocess.Popen,
            r.shutil.which,
            r.spawn_hidden,
            r.start_adopter,
            r.process_win_sessions,
            r._companion_call,
            r.USE_COMPANION_RESUME,
            r.COMPANION_WAIT_SEC,
            r.COMPANION_POLL_SEC,
            r.COMPANION_QUICK_WAIT_SEC,
            r.current_live,
            r.current_logon,
        ) = self.saved
        self.tmp.cleanup()

    def item(self, sid, cwd, win=1, managed=False, flags=(), elevated=None, name=None):
        rec = {
            "session_id": sid,
            "cwd": cwd,
            "name": name if name is not None else "n-" + sid[:4],
            "name_source": "user",
            "flags": list(flags),
            "win_session": win,
            "managed": managed,
            "elevated": elevated,
        }
        return (rec, None)

    def test_project_key(self):
        """作業フォルダから連携アプリのプロジェクトキーを作る。プロジェクトの外は None。"""
        self.assertEqual(
            r.companion_project_key(DEV + r"\sample-app\projects\daily"),
            "developing/sample-app/projects/daily",
        )
        self.assertEqual(
            r.companion_project_key(r"f:\work\develop\working\memo"),
            "working/memo",
        )
        self.assertIsNone(r.companion_project_key(r"F:\Work\OST\2026-10-07_training"))
        self.assertIsNone(
            r.companion_project_key(DEV)
        )  # 親そのものはプロジェクトではない
        self.assertIsNone(r.companion_project_key(""))

    def write_settings(self, data):
        with open(self.settings_path, "w", encoding="utf-8") as f:
            json.dump(data, f)

    def test_project_roots_follow_companion_settings(self):
        """連携アプリの設定の developing_dir・working_dir を、連携アプリと同じ解釈で使う。"""
        dev = os.path.join(self.tmp.name, "dev")
        self.write_settings(
            {"port": 5002, "developing_dir": "  " + dev + "  ", "working_dir": ""}
        )
        self.assertEqual(
            r.companion_project_key(os.path.join(dev, "app")), "developing/app"
        )
        # 設定で別の場所を指したら、元の場所はもうプロジェクトではない
        self.assertIsNone(r.companion_project_key(DEV + r"\sample-app"))
        # 空のキーの置き場は使わない（連携アプリも未設定の置き場は使わない）
        self.assertIsNone(r.companion_project_key(r"F:\Work\develop\working\memo"))
        # 環境変数を展開する
        os.environ["RESUMER_TEST_ROOT"] = self.tmp.name
        self.addCleanup(os.environ.pop, "RESUMER_TEST_ROOT", None)
        self.write_settings({"working_dir": r"%RESUMER_TEST_ROOT%\work"})
        self.assertEqual(
            r.companion_project_key(os.path.join(self.tmp.name, "work", "m")),
            "working/m",
        )

    def test_project_roots_drive_root_and_home(self):
        """ドライブ直下の置き場と ~ の展開。"""
        self.write_settings({"developing_dir": "D:\\", "working_dir": r"~\work"})
        self.assertEqual(r.companion_project_key(r"d:\proj\sub"), "developing/proj/sub")
        self.assertEqual(
            r.companion_project_key(os.path.join(os.path.expanduser("~"), "work", "m")),
            "working/m",
        )

    def test_project_roots_unset_or_bad_settings_are_not_used(self):
        """キーが無い・文字列でない値・壊れた設定・dict でない設定・設定が無いときは、
        連携アプリ経由にしない（従来の開き方）。決め打ちの場所を勝手に既定にしない。"""
        path = DEV + r"\sample-app"
        self.write_settings({"port": 5002})
        r._missing_root_logged.clear()
        with self.assertLogs(r.log, "INFO") as logs:
            self.assertIsNone(r.companion_project_key(path))
            self.assertIsNone(r.companion_project_key(path))
        # 欠けていることはプロセスごとに1回だけ知らせる
        self.assertEqual(len([m for m in logs.output if "developing_dir" in m]), 1)
        self.write_settings({"developing_dir": 5})
        self.assertIsNone(r.companion_project_key(path))
        self.write_settings(["x"])
        self.assertIsNone(r.companion_project_key(path))
        self.assertEqual(r.companion_url(), "http://127.0.0.1:5002")
        with open(self.settings_path, "w", encoding="utf-8") as f:
            f.write("{壊れた")
        self.assertIsNone(r.companion_project_key(path))
        os.remove(self.settings_path)
        self.assertIsNone(r.companion_project_key(path))
        # 経路も従来の開き方になる
        rec, _ = self.item(SID_A, DEV + r"\a")
        self.assertIsNone(r.web_route_key(rec))

    def test_body_carries_mode_session_and_elevation(self):
        """権限モード・元のセッション番号・再起動前の権限を引き継ぐ。"""
        rec, _ = self.item(
            SID_A, DEV + r"\a", win=0, flags=["--dangerously-skip-permissions"]
        )
        body = r.companion_body(rec, None)
        self.assertEqual(body["project"], "developing/a")
        self.assertEqual(body["resume"], SID_A)
        self.assertEqual(body["win_session"], "0")
        self.assertEqual(body["permission_mode"], "bypassPermissions")
        self.assertNotIn("elevation", body)  # 読めなかった（セッション0）は既定に任せる
        rec, _ = self.item(
            SID_A,
            DEV + r"\a",
            win=None,
            flags=["--permission-mode", "dontAsk", "--model", "opus"],
            elevated=False,
        )
        body = r.companion_body(rec, None)
        self.assertEqual(body["win_session"], "1")
        self.assertEqual(body["permission_mode"], "dontAsk")
        self.assertNotIn(
            "model", body
        )  # 記録の正式な ID は連携アプリが断るので送らない
        rec, _ = self.item(SID_A, DEV + r"\a", flags=["--permission-mode", "default"])
        self.assertNotIn("permission_mode", r.companion_body(rec, None))
        self.assertEqual(body["elevation"], "standard")
        rec, _ = self.item(SID_A, DEV + r"\a", elevated=True)
        info = r.TranscriptInfo(path="x", permission_mode="acceptEdits")
        body = r.companion_body(rec, info)
        self.assertEqual(body["elevation"], "admin")
        self.assertEqual(body["permission_mode"], "acceptEdits")

    def test_routes_project_sessions_through_companion(self):
        """連携アプリのプロジェクトのものは連携アプリに頼み、窓は出さない。外のものは従来どおり。"""
        res = r.launch(
            [self.item(SID_A, DEV + r"\a"), self.item(SID_B, r"F:\elsewhere")],
            running_ids=set(),
            running_names=set(),
        )
        self.assertEqual([b["resume"] for b in self.posts], [SID_A])
        self.assertEqual(sorted(res.launched), sorted([SID_A, SID_B]))
        # 外のもの（人が使っていたタブ）だけ Windows Terminal で開く
        self.assertEqual(len(self.popen), 1)
        self.assertIn(SID_B, self.popen[0])
        self.assertNotIn(SID_A, " ".join(self.popen[0]))
        self.assertIn("連携アプリ経由", res.message)
        self.assertGreaterEqual(res.hidden, 1)  # 画面は閉じずに案内を残す
        self.assertEqual(self.adopted, [])  # 台帳には連携アプリが自分で載せる

    def test_restore_notice_goes_to_companion_pids(self):
        """連携アプリ経由で起こしたものの pid を、復元後の知らせの係へ渡す。"""
        notified = []
        with mock.patch.object(r, "start_notifier", notified.extend):
            r.launch(
                [self.item(SID_A, DEV + r"\a"), self.item(SID_B, r"F:\elsewhere")],
                running_ids=set(),
                running_names=set(),
            )
        # 従来の開き方（タブ）で開いたものは台帳に無く送れないので渡さない
        self.assertEqual(notified, [4242])

    def test_unresponsive_companion_falls_back(self):
        """連携アプリが応答しなければ、待ったあとで従来の開き方に戻す（復旧は止めない）。"""
        r._companion_call = lambda method, path, body, timeout: (
            None,
            {"error": "refused"},
        )
        res = r.launch(
            [
                self.item(SID_A, DEV + r"\a"),
                self.item(SID_B, DEV + r"\b", win=0, managed=True),
            ],
            running_ids=set(),
            running_names=set(),
        )
        self.assertEqual(sorted(res.launched), sorted([SID_A, SID_B]))
        self.assertEqual(len(self.popen), 1)  # タブで開いた（従来）
        self.assertEqual(len(self.hidden), 1)  # 裏のものは従来どおり画面なしで
        self.assertIn("応答しなかった", res.message)
        self.assertIn("/clear を送れません", res.message)

    def test_refused_falls_back_but_maybe_started_does_not(self):
        """断られた（404 等）ものは従来へ戻す。起きているかもしれないもの（時間切れ・502・
        「いま動いています」の400）は、二重に起こさないよう戻さずに確認中にする。"""
        sid_c = "33333333-3333-3333-3333-333333333333"
        sid_d = "44444444-4444-4444-4444-444444444444"
        self.reply = {
            SID_A: (404, {"ok": False, "error": "プロジェクトが見つかりません"}),
            SID_B: (502, {"ok": False, "error": "登録されませんでした"}),
            sid_c: (None, {"error": "timed out"}),
            sid_d: (400, {"ok": False, "error": "その会話はいま動いています"}),
        }
        res = r.launch(
            [
                self.item(SID_A, DEV + r"\a"),
                self.item(SID_B, DEV + r"\b"),
                self.item(sid_c, DEV + r"\c"),
                self.item(sid_d, DEV + r"\d"),
            ],
            running_ids=set(),
            running_names=set(),
        )
        self.assertEqual(res.launched, [SID_A])  # 断られたものだけ従来の開き方で開いた
        self.assertEqual(len(self.popen), 1)
        self.assertIn(SID_A, self.popen[0])
        self.assertEqual(sorted(res.pending), sorted([SID_B, sid_c]))
        self.assertEqual(
            res.skipped, [sid_d]
        )  # 「いま動いています」はすでに動いていたもの
        self.assertIn("断った", res.message)
        # 確認中のものは「直前に開いた」に残す（すぐには開き直さない）
        recent = r.recently_launched(time.time())
        for sid in (SID_B, sid_c):
            self.assertIn(sid, recent)

    def test_already_running_is_not_counted_as_failed(self):
        """連携アプリが「いま動いています」と答えたもの・戻す直前に動いていたものは、
        開けなかったものに数えない（画面に「開けませんでした」と誤って出ないように）。"""
        self.reply = {
            SID_A: (400, {"ok": False, "error": "その会話はいま動いています（pid=1）"})
        }
        res = r.launch(
            [self.item(SID_A, DEV + r"\a")], running_ids=set(), running_names=set()
        )
        self.assertEqual(res.skipped, [SID_A])
        self.assertNotIn(SID_A, res.failures)
        r._companion_call = lambda method, path, body, timeout: (
            None,
            {"error": "refused"},
        )
        self.live_now = [r.LiveSession(SID_B, 5, None, DEV + r"\b")]
        res = r.launch(
            [self.item(SID_B, DEV + r"\b")], running_ids=set(), running_names=set()
        )
        self.assertEqual(res.skipped, [SID_B])
        self.assertNotIn(SID_B, res.failures)

    def test_refused_before_spawn_falls_back_and_is_counted(self):
        """起こす前の検証で断ったと分かる 400 は従来へ戻し、戻した件数を結果に持たせる
        （画面が自動で閉じずに「/clear を送れない」知らせを残すため）。"""
        self.reply = {
            SID_A: (
                400,
                {
                    "ok": False,
                    "error": "このプロジェクトに、その会話の記録が見つかりません: x",
                },
            ),
            SID_B: (
                400,
                {
                    "ok": False,
                    "error": "claude の設定ファイルを更新できませんでした: x",
                },
            ),
        }
        res = r.launch(
            [self.item(SID_A, DEV + r"\a"), self.item(SID_B, DEV + r"\b")],
            running_ids=set(),
            running_names=set(),
        )
        self.assertEqual(sorted(res.launched), sorted([SID_A, SID_B]))
        self.assertEqual(res.web_fallback, 2)
        self.assertEqual(res.pending, [])
        self.assertIn("/clear を", res.message)

    def test_fallback_count_excludes_rechecked_running(self):
        """戻した件数（web_fallback）に、戻す直前に動いていたものは入れない。"""
        r._companion_call = lambda method, path, body, timeout: (
            None,
            {"error": "refused"},
        )
        self.live_now = [r.LiveSession(SID_B, 5, None, DEV + r"\b")]
        res = r.launch(
            [self.item(SID_A, DEV + r"\a"), self.item(SID_B, DEV + r"\b")],
            running_ids=set(),
            running_names=set(),
        )
        self.assertEqual(res.web_fallback, 1)
        self.assertEqual(res.skipped, [SID_B])
        self.assertEqual(res.web_ids, [])

    def test_web_ids_mark_rows_opened_through_companion(self):
        """連携アプリ経由で起こしたもの（確認中を含む）は web_ids に入り、従来で開いたものは入らない。"""
        sid_c = "33333333-3333-3333-3333-333333333333"
        self.reply = {SID_B: (502, {"ok": False, "error": "登録されませんでした"})}
        res = r.launch(
            [
                self.item(SID_A, DEV + r"\a"),
                self.item(SID_B, DEV + r"\b"),
                self.item(sid_c, r"F:\elsewhere"),
            ],
            running_ids=set(),
            running_names=set(),
        )
        self.assertEqual(sorted(res.web_ids), sorted([SID_A, SID_B]))

    def test_result_log_counts_add_up(self):
        """結果の1行の件数は、頼んだ＝開いた＋確認中＋すでに動いていた＋開けなかった になる。"""
        sid_d = "44444444-4444-4444-4444-444444444444"
        self.reply = {SID_B: (502, {"ok": False, "error": "登録されませんでした"})}
        items = [
            self.item(SID_A, DEV + r"\a"),
            self.item(SID_B, DEV + r"\b"),
            self.item(SID_C, r"F:\elsewhere"),
            self.item(sid_d, DEV + r"\d"),
        ]
        with self.assertLogs(r.log, "INFO") as cm:
            res = r.launch(items, running_ids={sid_d}, running_names=set())
        total = (
            len(res.launched) + len(res.pending) + len(res.skipped) + len(res.failures)
        )
        self.assertEqual(total, len(items))
        line = [m for m in cm.output if "復元の結果" in m]
        self.assertEqual(len(line), 1)
        self.assertIn("頼んだ 4 件", line[0])
        self.assertIn("確認中 1 件・すでに動いていた 1 件", line[0])

    def test_error_after_spawn_is_pending_not_fallback(self):
        """起こしたあとに出たエラー（時間切れ・別のセッションで起きた・500）は、起きている
        かもしれないので従来へ戻さず確認中にする（二重に起こさない）。"""
        sid_c = "33333333-3333-3333-3333-333333333333"
        self.reply = {
            SID_A: (
                400,
                {
                    "ok": False,
                    "error": "セッション1での起動が 30 秒以内に完了しませんでした",
                },
            ),
            SID_B: (
                400,
                {
                    "ok": False,
                    "error": "セッション1を指定しましたが、セッション0で起動されました",
                },
            ),
            sid_c: (500, {"ok": False, "error": "セッションの起動に失敗しました: x"}),
        }
        res = r.launch(
            [self.item(x, DEV + "\\" + x[:4]) for x in (SID_A, SID_B, sid_c)],
            running_ids=set(),
            running_names=set(),
        )
        self.assertEqual(self.popen, [])
        self.assertEqual(self.hidden, [])
        self.assertEqual(sorted(res.pending), sorted([SID_A, SID_B, sid_c]))

    def test_unexpected_exception_does_not_stop_everything(self):
        """連携アプリへの依頼で想定外の例外が出ても、全体を止めず、その分は確認中にする。"""

        def boom(method, path, body, timeout):
            if method == "GET":
                return 400, {}
            if body["resume"] == SID_B:
                raise RuntimeError("壊れた応答")
            return 200, {"ok": True, "session": {"pid": 1}}

        r._companion_call = boom
        res = r.launch(
            [
                self.item(SID_A, DEV + r"\a"),
                self.item(SID_B, DEV + r"\b"),
                self.item("33333333-3333-3333-3333-333333333333", r"F:\elsewhere"),
            ],
            running_ids=set(),
            running_names=set(),
        )
        self.assertIn(SID_A, res.launched)
        self.assertEqual(res.pending, [SID_B])
        self.assertEqual(len(self.popen), 1)  # 連携アプリの外のものも開いている
        self.assertIn(SID_A, r.recently_launched(time.time()))

    def test_name_overlap_goes_traditional(self):
        """同じ名前が重なって名前を外す予定のものは、名前を外せない連携アプリには回さない。"""
        res = r.launch(
            [
                self.item(SID_A, DEV + r"\a", name="dup"),
                self.item(SID_B, DEV + r"\b", name="dup"),
            ],
            running_ids=set(),
            running_names=set(),
        )
        self.assertEqual([b["resume"] for b in self.posts], [SID_A])
        self.assertEqual(len(self.popen), 1)
        self.assertIn(SID_B, self.popen[0])
        self.assertNotIn("--name=dup", self.popen[0])
        self.assertEqual(sorted(res.launched), sorted([SID_A, SID_B]))

    def test_waits_long_only_right_after_logon(self):
        """連携アプリの応答を長く待つのはログオン直後だけ。手で開くときは短く見切る。"""
        r.COMPANION_QUICK_WAIT_SEC = 5
        r.current_logon = lambda: r.LogonInfo("k", time.time() - 3600)
        self.assertEqual(r.companion_wait_sec(), 5)
        r.current_logon = lambda: r.LogonInfo("k", time.time() - 60)
        self.assertEqual(r.companion_wait_sec(), r.COMPANION_WAIT_SEC)

    def test_wait_retries_until_companion_answers(self):
        """応答が無い間は待って試し直し、応答があれば進む。"""
        calls = []

        def slow(method, path, body, timeout):
            calls.append(method)
            if method == "GET" and calls.count("GET") < 3:
                return None, {"error": "refused"}
            if method == "GET":
                return 400, {}
            return 200, {"ok": True, "session": {"pid": 1}}

        r._companion_call = slow
        r.COMPANION_QUICK_WAIT_SEC = 10
        res = r.launch(
            [self.item(SID_A, DEV + r"\a")], running_ids=set(), running_names=set()
        )
        self.assertEqual(calls.count("GET"), 3)
        self.assertEqual(res.launched, [SID_A])

    def test_recheck_running_before_fallback(self):
        """待っている間に別の場所で開かれたものは、従来へ戻すときに開かない。"""
        r._companion_call = lambda method, path, body, timeout: (
            None,
            {"error": "refused"},
        )
        self.live_now = [r.LiveSession(SID_A, 5, None, DEV + r"\a")]
        res = r.launch(
            [self.item(SID_A, DEV + r"\a"), self.item(SID_B, DEV + r"\b")],
            running_ids=set(),
            running_names=set(),
        )
        self.assertIn(SID_A, res.skipped)
        self.assertEqual(len(self.popen), 1)
        self.assertNotIn(SID_A, " ".join(self.popen[0]))

    def test_disabled_keeps_old_behaviour(self):
        """切り替えを外せば、従来どおり（連携アプリには頼まない）。"""
        r.USE_COMPANION_RESUME = False
        r.launch(
            [self.item(SID_A, DEV + r"\a")], running_ids=set(), running_names=set()
        )
        self.assertEqual(self.posts, [])
        self.assertEqual(len(self.popen), 1)

    def test_record_keeps_elevation_when_unreadable(self):
        """権限が読めなかった回は、同じプロセスの間は前の値を残す。"""
        st = r.empty_state()
        live = r.LiveSession(SID_A, 10, None, "F:\\w", elevated=False)
        r.record_tick(st, [live], "run", 1000.0, "k")
        live.elevated = None
        r.record_tick(st, [live], "run", 1060.0, "k")
        self.assertIs(st["sessions"][SID_A]["elevated"], False)
        other = r.LiveSession(SID_A, 11, None, "F:\\w", elevated=None)  # 別のプロセス
        r.record_tick(st, [other], "run", 1120.0, "k")
        self.assertIsNone(st["sessions"][SID_A]["elevated"])


class TestEndSession(unittest.TestCase):
    """終了の知らせ（WM_QUERYENDSESSION）を受けたときの扱い。"""

    def test_closed_all_then_reboot_soon_is_not_previous(self):
        """全部閉じて5分後に再起動しても、知らせを受けていれば閉じたものを出さない。

        （15分の幅だけだと、閉じたものもチェック済みで出ていた）
        """
        st = r.empty_state()
        r.record_tick(st, [live(SID_A)], "run1", 1000)
        for t in range(1060, 1300, 60):
            r.record_tick(st, [], "run1", t)
        r.mark_ending(st, "run1", 1300)
        r.record_tick(st, [], "run2", 9000)
        cands, _, end = r.classify(st, set(), 9000)
        self.assertIsNone(end)
        self.assertFalse(any(c.checked for c in cands))
        # 知らせが無ければ（従来）15分の幅で前回分に出る
        del st["runs"]["run1"]["ending_at"]
        cands, _, end = r.classify(st, set(), 9000)
        self.assertEqual([c.record["session_id"] for c in cands if c.checked], [SID_A])

    def test_running_at_ending_is_previous(self):
        """知らせの直前（最後の記録）まで動いていたものは前回分。"""
        st = r.empty_state()
        r.record_tick(st, [live(SID_A), live(SID_B)], "run1", 1000)
        r.record_tick(st, [live(SID_A), live(SID_B)], "run1", 1060)
        r.mark_ending(st, "run1", 1110)  # 最後の記録の50秒後に知らせ
        r.record_tick(st, [], "run2", 9000)
        cands, _, end = r.classify(st, set(), 9000)
        self.assertEqual(end, 1060)
        self.assertEqual(
            {c.record["session_id"] for c in cands if c.checked}, {SID_A, SID_B}
        )

    def test_paused_then_resumed_when_stale(self):
        """知らせのあとは記録を止め、取りやめの知らせが無くても10分で再開する。"""
        st = r.empty_state()
        r.record_tick(st, [live(SID_A)], "run1", 1000)
        r.mark_ending(st, "run1", 1000)
        self.assertTrue(r.ending_paused(st, "run1", 1000 + 60))
        self.assertFalse(r.ending_paused(st, "run1", 1000 + r.ENDING_STALE_SECONDS))
        self.assertNotIn("ending_at", st["runs"]["run1"])
        # 取りやめの知らせで外す
        r.mark_ending(st, "run1", 2000)
        self.assertTrue(r.clear_ending(st, "run1"))
        self.assertFalse(r.ending_paused(st, "run1", 2010))
        self.assertFalse(r.clear_ending(st, "run1"))

    def test_watcher_receives_messages(self):
        """見えない窓が WM_QUERYENDSESSION／取りやめを受け、終了を妨げない（TRUE を返す）。"""
        import ctypes
        import ctypes.wintypes as wt

        calls = []
        w = r.EndSessionWatcher(
            lambda: calls.append("ending"), lambda: calls.append("cancelled")
        )
        self.assertTrue(w.start())
        try:
            u = ctypes.WinDLL("user32")
            u.SendMessageW.restype = ctypes.c_ssize_t
            u.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
            u.IsWindowVisible.argtypes = [wt.HWND]
            self.assertFalse(u.IsWindowVisible(w.hwnd))
            self.assertEqual(u.SendMessageW(w.hwnd, r.WM_QUERYENDSESSION, 0, 0), 1)
            u.SendMessageW(w.hwnd, r.WM_ENDSESSION, 0, 0)  # 取りやめ
            self.assertEqual(calls, ["ending", "cancelled"])
        finally:
            w.stop()
        self.assertIsNone(w.hwnd)

    def test_reboot_right_after_sleep_keeps_previous(self):
        """8時間スリープし、復帰30秒後（記録の前）に再起動しても前回分を落とさない。

        （評価で見つかった: 知らせの時刻を基準にすると全部落ちていた）
        """
        st = r.empty_state()
        r.record_tick(st, [live(SID_A)], "run1", 1000)
        r.mark_ending(st, "run1", 1000 + 8 * 3600 + 30)
        r.record_tick(st, [], "run2", 90000)
        cands, _, end = r.classify(st, set(), 90000)
        self.assertEqual(end, 1000)
        self.assertEqual([c.record["session_id"] for c in cands if c.checked], [SID_A])

    def test_second_ending_keeps_first_time(self):
        """止めている最中の2回目の知らせで、印の時刻を書き直さない。"""
        st = r.empty_state()
        r.record_tick(st, [live(SID_A)], "run1", 1000)
        r.mark_ending(st, "run1", 1030)
        r.mark_ending(st, "run1", 1270)
        self.assertEqual(st["runs"]["run1"]["ending_at"], 1030)
        r.record_tick(st, [], "run2", 9000)
        cands, _, _ = r.classify(st, set(), 9000)
        self.assertEqual([c.record["session_id"] for c in cands if c.checked], [SID_A])

    def _recorder(self, lives, clock):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        offers = []
        rec = r.DaemonRecorder(
            r.empty_state(),
            "run1",
            r.LogonInfo("1:1", 1),
            lambda st, lv, now: offers.append(now),
            live_fn=lambda: lives.pop(0) if lives else [],
            state_path=os.path.join(tmp, "state.json"),
            clock=lambda: clock[0],
        )
        return rec, offers, os.path.join(tmp, "state.json")

    def test_recorder_paths(self):
        """記録・知らせ・取りやめ・10分での再開を、常駐と同じ部品で通す。"""
        clock = [1000.0]
        rec, offers, path = self._recorder([[live(SID_A)]] * 5, clock)
        rec.on_ending()  # まだ1回も記録していない → 印を書かない
        self.assertNotIn("run1", rec.state["runs"])
        self.assertTrue(rec.tick())
        self.assertEqual(offers, [1000.0])
        clock[0] = 1030
        rec.on_ending()
        with open(path, encoding="utf-8") as fp:
            self.assertEqual(json.load(fp)["runs"]["run1"]["ending_at"], 1030)
        clock[0] = 1090
        self.assertFalse(rec.tick())  # 止めている間は記録しない
        self.assertEqual(rec.state["runs"]["run1"]["last_tick"], 1000)
        rec.on_cancelled()
        self.assertTrue(rec.tick())
        self.assertEqual(offers, [1000.0])  # 画面の申し出は1回だけ
        clock[0] = 1100
        rec.on_ending()
        clock[0] = 1100 + r.ENDING_STALE_SECONDS
        self.assertTrue(rec.tick())  # 取りやめを取りこぼしても10分で再開
        self.assertNotIn("ending_at", rec.state["runs"]["run1"])

    def _launch_recorder(self, codes):
        """復元画面のプロセスを偽物にした常駐。codes は出すたびの終了コード（None は動作中）。"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        procs = []

        class FakeProc:
            def __init__(self, code):
                self.code = code

            def poll(self):
                return self.code

        def offer(st, lv, now):
            tag = f"P@{len(procs)}"
            st.setdefault("offered_runs", []).append(tag)
            procs.append(FakeProc(codes[len(procs)]))
            return r.OfferLaunch(procs[-1], tag)

        rec = r.DaemonRecorder(
            r.empty_state(),
            "run1",
            r.LogonInfo("1:1", 1),
            offer,
            live_fn=lambda: [],
            state_path=os.path.join(tmp, "state.json"),
            clock=lambda: 1000.0,
        )
        return rec, procs

    def test_failed_offer_is_cancelled_and_relaunched_once(self):
        """復元画面が中で失敗したら「出した」を取り消し、1回だけ出し直す。"""
        bad = r.GUI_FAILED_CODE
        rec, procs = self._launch_recorder([bad, bad])
        rec.tick()
        self.assertEqual(rec.state["offered_runs"], ["P@0"])
        with self.assertLogs(r.log, "WARNING"):
            rec.tick()  # 1回目の失敗を見て取り消し、同じ記録で出し直す
        self.assertEqual(len(procs), 2)
        self.assertEqual(rec.state["offered_runs"], ["P@1"])
        with self.assertLogs(r.log, "ERROR"):
            rec.tick()  # 2回目も失敗 → 取り消すが、もう出さない
        rec.tick()
        self.assertEqual(len(procs), 2)
        self.assertEqual(rec.state["offered_runs"], [])

    def _web_daemon(self, codes):
        """STARTUP_GUI_WEB=True の常駐を、本物の申し出（daemon_offer）と偽の Popen で組む。

        codes は出すたびの終了コード（None は動作中）。戻り値は (rec, cmds)。
        """
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        cmds = []

        class FakeProc:
            def __init__(self, code):
                self.code = code

            def poll(self):
                return self.code

        def fake_popen(cmd, **kw):
            cmds.append(cmd)
            return FakeProc(codes[len(cmds) - 1])

        for name, value in (
            ("STARTUP_GUI_WEB", True),
            ("save_json", lambda path, data, **kw: None),
            ("DATA_DIR", td.name),
        ):
            p = mock.patch.object(r, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(r.subprocess, "Popen", fake_popen)
        p.start()
        self.addCleanup(p.stop)
        st = r.empty_state()
        r.record_tick(st, [live(SID_A)], "R1", 1000, "1:111")
        rec = r.DaemonRecorder(
            st,
            "R2",
            r.LogonInfo("1:222", 1900),
            lambda s, lv, now: r.daemon_offer(rec, s, lv, now),
            live_fn=lambda: [],
            state_path=os.path.join(td.name, "state.json"),
            clock=lambda: 2000.0,
        )
        return rec, cmds

    def test_web_failure_is_relaunched_with_tkinter(self):
        """pywebview 版が中で失敗したら、出し直しは tkinter 版（--web なし）で行う。"""
        rec, cmds = self._web_daemon([r.GUI_FAILED_CODE, None])
        rec.tick()
        with self.assertLogs(r.log, "WARNING") as cm:
            rec.tick()
        self.assertEqual(["--web" in c for c in cmds], [True, False])
        self.assertEqual(cmds[1][-3:], ["gui", "--startup", "--tk"])
        self.assertTrue(any("tkinter 版で" in m for m in cm.output))
        rec.tick()
        self.assertEqual(len(cmds), 2)  # tkinter 版は動いている。出し直さない

    def test_web_closed_from_outside_keeps_web(self):
        """pywebview 版を外から閉じた（1・例外なし）ときは出し直さず、失敗の印も立てない。"""
        rec, cmds = self._web_daemon([1])
        rec.tick()
        with self.assertLogs(r.log, "INFO") as cm:
            rec.tick()
        rec.tick()
        self.assertEqual(len(cmds), 1)
        self.assertFalse(rec.web_failed)
        self.assertTrue(any("出し直しません" in m for m in cm.output))

    def test_offer_popen_adds_web_flag(self):
        """web なら gui --startup --web、予備なら --tk を付ける（既定は STARTUP_GUI_WEB）。"""
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        cmds = []

        def fake_popen(cmd, **kw):
            cmds.append(cmd)
            return object()

        saved = (r.subprocess.Popen, r.save_json, r.DATA_DIR)
        r.subprocess.Popen = fake_popen
        r.save_json = lambda path, data, **kw: None
        r.DATA_DIR = td.name
        try:
            for web in (True, None, False):
                st = r.empty_state()
                r.record_tick(st, [live(SID_A)], "R1", 1000, "1:111")
                r.record_tick(st, [], "R2", 2000, "1:222")
                launch = r.maybe_offer_restore(
                    st, set(), 2000, r.LogonInfo("1:222", 1900), web=web
                )
                expect = r.STARTUP_GUI_WEB if web is None else web
                self.assertEqual(launch.web, expect)
        finally:
            r.subprocess.Popen, r.save_json, r.DATA_DIR = saved
        self.assertEqual(cmds[0][-3:], ["gui", "--startup", "--web"])
        self.assertEqual("--web" in cmds[1], r.STARTUP_GUI_WEB)
        self.assertEqual("--tk" in cmds[1], not r.STARTUP_GUI_WEB)
        self.assertNotIn("--tk", cmds[0])
        self.assertEqual(cmds[2][-3:], ["gui", "--startup", "--tk"])

    def test_offer_closed_from_outside_is_not_relaunched(self):
        """タスクマネージャー等で外から閉じた（1 で終わった）画面は出し直さない。"""
        rec, procs = self._launch_recorder([1])
        rec.tick()
        rec.tick()
        rec.tick()
        self.assertEqual(len(procs), 1)
        self.assertEqual(rec.state["offered_runs"], ["P@0"])

    def test_offer_crashed_before_logging_is_relaunched(self):
        """1 で終わっても stderr に Traceback があれば（起動の途中で落ちた）出し直す。"""
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        err = os.path.join(td.name, r.GUI_STDERR_NAME)
        with open(err, "w", encoding="utf-8") as fp:
            fp.write('  File "resumer.py", line 1\n    def x(:\nSyntaxError: 試験\n')
        rec, procs = self._launch_recorder([1, None])
        rec.tick()
        rec._launch.stderr_path = err
        with self.assertLogs(r.log, "ERROR") as cm:
            rec.tick()
        self.assertTrue(any("SyntaxError: 試験" in m for m in cm.output))
        self.assertEqual(len(procs), 2)
        self.assertEqual(rec.state["offered_runs"], ["P@1"])

    def test_offer_not_relaunched_when_stderr_has_no_exception(self):
        """1 で終わり stderr に例外でない文字だけがあるなら、外から閉じたとみなす。"""
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        err = os.path.join(td.name, r.GUI_STDERR_NAME)
        with open(err, "w", encoding="utf-8") as fp:
            fp.write("note\n")
        rec, procs = self._launch_recorder([1])
        rec.tick()
        rec._launch.stderr_path = err
        rec.tick()
        rec.tick()
        self.assertEqual(len(procs), 1)
        self.assertEqual(rec.state["offered_runs"], ["P@0"])

    def test_offer_popen_gets_stderr_file_and_utf8(self):
        """復元画面の起動に、DATA_DIR の受け皿と PYTHONIOENCODING=utf-8 を渡す。"""
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        st = r.empty_state()
        r.record_tick(st, [live(SID_A)], "R1", 1000, "1:111")
        r.record_tick(st, [], "R2", 2000, "1:222")
        seen = {}

        def fake_popen(cmd, **kw):
            seen.update(kw, name=getattr(kw.get("stderr"), "name", None))
            return object()

        saved = (r.subprocess.Popen, r.save_json, r.DATA_DIR)
        r.subprocess.Popen = fake_popen
        r.save_json = lambda path, data, **kw: None
        r.DATA_DIR = td.name
        try:
            launch = r.maybe_offer_restore(st, set(), 2000, r.LogonInfo("1:222", 1900))
        finally:
            r.subprocess.Popen, r.save_json, r.DATA_DIR = saved
        expected = os.path.join(td.name, r.GUI_STDERR_NAME)
        self.assertEqual(seen["name"], expected)
        self.assertEqual(seen["env"]["PYTHONIOENCODING"], "utf-8")
        self.assertEqual(launch.stderr_path, expected)

    def test_gui_callback_exception_goes_to_log(self):
        """画面のボタン処理等の例外は stderr ではなくログへ書く。"""
        import resumer_gui as g

        try:
            raise ValueError("callback-test")
        except ValueError:
            info = sys.exc_info()
        with self.assertLogs(r.log, "ERROR") as cm:
            g.log_callback_exception(*info)
        self.assertTrue(any("callback-test" in m for m in cm.output))

    def test_offer_launch_reads_real_stderr(self):
        """本物のプロセスが stderr に残した Traceback を読む。外から閉じた形（空）は読まない。"""
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        bad = os.path.join(td.name, "bad.py")
        with open(bad, "w", encoding="utf-8") as fp:
            fp.write("def x(:\n")
        cases = [
            (["-c", "raise RuntimeError('runtime-test')"], "runtime-test"),
            # 起動した本体の構文エラーは Traceback の見出しが付かない
            ([bad], "SyntaxError"),
            (["-c", "import sys; sys.stderr.write('note'); raise SystemExit(1)"], ""),
            (["-c", "raise SystemExit(1)"], ""),
        ]
        for i, (args, expected) in enumerate(cases):
            path = os.path.join(td.name, f"err{i}.log")
            with open(path, "w", encoding="utf-8") as fp:
                proc = subprocess.Popen([sys.executable, *args], stderr=fp)
                proc.wait(timeout=60)
            launch = r.OfferLaunch(proc, "t", path)
            self.assertEqual(launch.failed_code(), 1)
            if expected:
                self.assertIn(expected, launch.traceback_text())
            else:
                self.assertEqual(launch.traceback_text(), "")

    def test_main_gui_import_failure_returns_failed_code(self):
        """復元画面のモジュールを読み込めなければ、ログに残して GUI_FAILED_CODE で終わる。"""
        saved = (r.setup_logging, sys.modules.get("resumer_gui", "absent"))
        r.setup_logging = lambda: None
        sys.modules["resumer_gui"] = None  # import が ImportError になる
        try:
            with self.assertLogs(r.log, "ERROR"):
                self.assertEqual(
                    r.main(["gui", "--startup", "--tk"]), r.GUI_FAILED_CODE
                )
        finally:
            r.setup_logging = saved[0]
            if saved[1] == "absent":
                sys.modules.pop("resumer_gui", None)
            else:
                sys.modules["resumer_gui"] = saved[1]

    def test_offer_launch_reads_real_exit_codes(self):
        """本物のプロセスの終了コードを OfferLaunch で読む。"""
        py = sys.executable
        cases = [
            (f"raise SystemExit({r.GUI_FAILED_CODE})", r.GUI_FAILED_CODE),
            ("pass", None),
        ]
        for code_src, expected in cases:
            proc = subprocess.Popen([py, "-c", code_src])
            proc.wait(timeout=60)
            launch = r.OfferLaunch(proc, "t")
            self.assertTrue(launch.finished())
            self.assertEqual(launch.failed_code(), expected)

    def test_run_gui_returns_failed_code_on_exception(self):
        """画面の中で例外が起きたら、ログに残して GUI_FAILED_CODE で終わる。"""
        import resumer_gui as g

        saved = r.single_instance

        def boom(name):
            raise RuntimeError("試験の失敗")

        r.single_instance = boom
        try:
            with self.assertLogs(r.log, "ERROR"):
                self.assertEqual(g.run_gui(startup=True), r.GUI_FAILED_CODE)
        finally:
            r.single_instance = saved

    def test_run_gui_logs_callback_exception_instead_of_stderr(self):
        """ボタン処理等の例外は stderr でなくログへ書き、画面は 0 で終わる。

        stderr に例外が残ると、常駐は「起動の途中で落ちた」とみなして出し直すため。
        """
        import resumer_gui as g

        class FakeRoot:
            def mainloop(self):
                # tk がボタン処理の例外を受けたときと同じ呼び方をする
                try:
                    raise ValueError("試験のボタン処理の失敗")
                except ValueError as exc:
                    self.report_callback_exception(type(exc), exc, exc.__traceback__)

        class FakeApp:
            def __init__(self, root, startup):
                pass

        saved = (
            r.single_instance,
            g.tk.Tk,
            g.ResumerApp,
            g.enable_dpi_awareness,
            g.bring_to_front,
        )
        r.single_instance = lambda name: object()
        g.tk.Tk = FakeRoot
        g.ResumerApp = FakeApp
        g.enable_dpi_awareness = lambda: None
        g.bring_to_front = lambda root, startup: None
        try:
            with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                with self.assertLogs(r.log, "ERROR") as logs:
                    self.assertEqual(g.run_gui(startup=False), 0)
            self.assertIn("試験のボタン処理の失敗", "\n".join(logs.output))
            self.assertEqual(err.getvalue(), "")
        finally:
            (
                r.single_instance,
                g.tk.Tk,
                g.ResumerApp,
                g.enable_dpi_awareness,
                g.bring_to_front,
            ) = saved

    def test_offer_running_or_ok_is_kept(self):
        """動いている間・0 で終わったときは「出した」を残し、出し直さない。"""
        rec, procs = self._launch_recorder([None])
        rec.tick()
        rec.tick()  # まだ動いている
        procs[0].code = 0
        rec.tick()  # 正しく終わった
        rec.tick()
        self.assertEqual(len(procs), 1)
        self.assertEqual(rec.state["offered_runs"], ["P@0"])

    def test_recorder_ending_during_scan_is_not_overwritten(self):
        """走査の間に知らせが来たら、その後の様子は書かない。"""
        clock = [1000.0]
        holder = {}

        def scan():
            holder["rec"].on_ending()  # 走査中（鍵の外）に知らせが届く
            return [live(SID_B)]

        rec, _, _ = self._recorder([], clock)
        holder["rec"] = rec
        rec.tick()  # 1回目は空で記録
        rec._live_fn = scan
        clock[0] = 1060
        self.assertFalse(rec.tick())
        self.assertNotIn(SID_B, rec.state["sessions"])
        self.assertEqual(rec.state["runs"]["run1"]["ending_at"], 1060)

    def test_recorder_ending_gives_up_quickly_when_locked(self):
        """鍵が取れなければ、待ち過ぎずに諦める（終了を妨げない）。"""
        rec, _, _ = self._recorder([[live(SID_A)]], [1000.0])
        rec.tick()
        rec.lock.acquire()
        try:
            t = time.monotonic()
            rec.on_ending()
            self.assertLess(time.monotonic() - t, 2.0)
        finally:
            rec.lock.release()
        self.assertNotIn("ending_at", rec.state["runs"]["run1"])

    def test_watcher_window_is_top_level_and_filters(self):
        """窓は最上位（一斉の知らせを受ける）で、アプリを閉じる依頼では止めない。"""
        import ctypes
        import ctypes.wintypes as wt

        calls = []
        w = r.EndSessionWatcher(
            lambda: calls.append("ending"), lambda: calls.append("cancelled")
        )
        self.assertTrue(w.start())
        try:
            u = ctypes.WinDLL("user32")
            u.GetAncestor.restype = wt.HWND
            u.GetAncestor.argtypes = [wt.HWND, wt.UINT]
            u.GetDesktopWindow.restype = wt.HWND
            u.SendMessageW.restype = ctypes.c_ssize_t
            u.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
            self.assertEqual(u.GetAncestor(w.hwnd, 1), u.GetDesktopWindow())
            closeapp = r.ENDSESSION_CLOSEAPP
            self.assertEqual(
                u.SendMessageW(w.hwnd, r.WM_QUERYENDSESSION, 0, closeapp), 1
            )
            u.SendMessageW(w.hwnd, r.WM_ENDSESSION, 1, closeapp)
            self.assertEqual(calls, [])
            u.SendMessageW(w.hwnd, r.WM_ENDSESSION, 1, 0)  # 問い合わせなしの終了
            self.assertEqual(calls, ["ending"])
        finally:
            w.stop()

    def test_watcher_never_blocks_on_error(self):
        """知らせの処理で例外が出ても、終了を妨げない。"""
        import ctypes
        import ctypes.wintypes as wt

        def boom():
            raise RuntimeError("試験")

        w = r.EndSessionWatcher(boom, boom)
        self.assertTrue(w.start())
        try:
            u = ctypes.WinDLL("user32")
            u.SendMessageW.restype = ctypes.c_ssize_t
            u.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
            self.assertEqual(u.SendMessageW(w.hwnd, r.WM_QUERYENDSESSION, 0, 0), 1)
        finally:
            w.stop()


@unittest.skipUnless(r.trial_roles, "trial_roles モジュールが無い（公開用の写し等）")
class TestTrialRoles(unittest.TestCase):
    """別の口座で起こす役（任意の trial_roles）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = self.tmp.name
        self.main = os.path.join(base, "main")
        self.cfg = os.path.join(base, "cfg")
        self.home = os.path.join(base, "home")
        for d in (self.main, self.cfg, self.home):
            os.makedirs(os.path.join(d, "sessions"))
        self.conf = {
            "config_dir": self.cfg,
            "home": self.home,
            "roles": {"sample-role"},
        }
        self.trial_cwd = "F:\\dev\\sample-role"
        self.saved = (
            r.CLAUDE_HOME,
            r.LAUNCHED_PATH,
            r.subprocess.Popen,
            r.shutil.which,
            r.spawn_hidden,
            r.start_adopter,
            r.process_win_sessions,
            r.load_trial_conf,
        )
        r.CLAUDE_HOME = self.main
        r.LAUNCHED_PATH = os.path.join(base, "launched.json")
        r.load_trial_conf = lambda: self.conf
        self.popen, self.hidden = [], []
        r.subprocess.Popen = lambda cmd, **kw: self.popen.append((cmd, kw))
        r.shutil.which = lambda name: "wt.exe" if name == "wt.exe" else None

        def fake_spawn_hidden(items, target, here):
            self.hidden.append(items)
            return [{"pid": 9000 + i} for i in range(len(items))]

        r.spawn_hidden = fake_spawn_hidden
        r.start_adopter = lambda pids: None
        r.process_win_sessions = lambda: {os.getpid(): 1}
        # managed の記録を隠れた起動に回すのは、連携アプリが有効なときだけ
        enable_companion(self, self.tmp.name)

    def tearDown(self):
        (
            r.CLAUDE_HOME,
            r.LAUNCHED_PATH,
            r.subprocess.Popen,
            r.shutil.which,
            r.spawn_hidden,
            r.start_adopter,
            r.process_win_sessions,
            r.load_trial_conf,
        ) = self.saved
        self.tmp.cleanup()

    def item(self, sid, cwd, win=1, managed=False):
        rec = {
            "session_id": sid,
            "cwd": cwd,
            "name": "",
            "name_source": "",
            "flags": [],
            "win_session": win,
            "managed": managed,
        }
        return (rec, None)

    def test_launch_env_adds_trial_three_only_for_trial_role(self):
        """別口座の作業場だけ CLAUDE_CONFIG_DIR・HOME・USERPROFILE が別口座の置き場になる。"""
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_X": "1"}):
            env = r.launch_env(self.trial_cwd, self.conf)
            other = r.launch_env("F:\\dev\\daily-report", self.conf)
            none = r.launch_env(self.trial_cwd, None)
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], self.cfg)
        self.assertEqual(env["HOME"], self.home)
        self.assertEqual(env["USERPROFILE"], self.home)
        self.assertNotIn("CLAUDE_CODE_X", env)  # CLAUDE* は落としたまま
        self.assertNotIn("CLAUDE_CONFIG_DIR", other)
        self.assertNotIn("CLAUDE_CONFIG_DIR", none)  # 設定なし＝今までどおり

    def test_trial_terminal_goes_to_own_console_with_trial_env(self):
        """別口座の作業場はタブにせず、自分のコンソールで別口座の env を渡して起こす。"""
        res = r.launch(
            [self.item(SID_A, self.trial_cwd), self.item(SID_B, "F:\\dev\\other")],
            running_ids=set(),
            running_names=set(),
        )
        self.assertEqual(set(res.launched), {SID_A, SID_B})
        wt = [c for c in self.popen if c[0][0] == "wt.exe"]
        consoles = [c for c in self.popen if c[0][0] != "wt.exe"]
        self.assertEqual(len(wt), 1)
        self.assertIn(SID_B, wt[0][0])
        self.assertNotIn(SID_A, wt[0][0])
        self.assertNotIn("CLAUDE_CONFIG_DIR", wt[0][1]["env"])
        self.assertEqual(len(consoles), 1)
        cmd, kw = consoles[0]
        self.assertIn(SID_A, cmd)
        self.assertEqual(kw["cwd"], self.trial_cwd)
        self.assertEqual(kw["env"]["CLAUDE_CONFIG_DIR"], self.cfg)

    def test_trial_role_is_not_launched_hidden(self):
        """隠れた起動（managed・background）は env を渡せないので、別口座の作業場は起こさない。"""
        res = r.launch(
            [
                self.item(SID_A, self.trial_cwd, managed=True),
                self.item(SID_B, "F:\\dev\\other", managed=True),
            ],
            running_ids=set(),
            running_names=set(),
        )
        self.assertEqual(res.launched, [SID_B])
        started = [i["cwd"] for items in self.hidden for i in items]
        self.assertEqual(started, ["F:\\dev\\other"])
        self.assertIn(SID_A, res.failures)
        self.assertIn("別口座の作業場", res.message)

    def test_resumable_here_matches_role_and_home(self):
        """別口座の作業場は別口座の置き場の会話だけ、ほかの作業場は既定の置き場の会話だけを再開する。"""

        def rec(cwd, home):
            return {"session_id": SID_A, "cwd": cwd, "source_home": home}

        other = "F:\\dev\\other"
        self.assertTrue(r.resumable_here(rec(self.trial_cwd, self.cfg), self.conf))
        self.assertFalse(r.resumable_here(rec(self.trial_cwd, self.main), self.conf))
        self.assertFalse(r.resumable_here(rec(self.trial_cwd, ""), self.conf))
        self.assertTrue(r.resumable_here(rec(other, ""), self.conf))
        self.assertFalse(r.resumable_here(rec(other, self.cfg), self.conf))
        # 設定なし（roles が空）なら、今までどおり既定の置き場の記録はすべて候補
        self.assertTrue(r.resumable_here(rec(self.trial_cwd, ""), None))
        self.assertTrue(r.resumable_here(rec(other, self.main), None))
        self.assertTrue(r.resumable_here(rec(other, self.main + "\\"), None))
        # roles を空に戻した後・trial_roles が読めないときも、別口座の置き場の会話は既定の置き場で再開しない
        self.assertFalse(r.resumable_here(rec(self.trial_cwd, self.cfg), None))
        with mock.patch.object(r, "trial_roles", None):
            self.assertFalse(r.resumable_here(rec(self.trial_cwd, self.cfg), None))
            self.assertTrue(r.resumable_here(rec(other, ""), None))

    def test_current_live_reads_trial_home_and_records_it(self):
        """生きているセッションは別口座の置き場の sessions も見て、置き場を記録に残す。"""
        for home, pid, sid, cwd in (
            (self.main, 101, SID_A, "F:\\dev\\other"),
            (self.cfg, 102, SID_B, self.trial_cwd),
        ):
            with open(
                os.path.join(home, "sessions", f"{pid}.json"), "w", encoding="utf-8"
            ) as f:
                json.dump({"pid": pid, "sessionId": sid, "cwd": cwd}, f)
        procs = {pid: r.ClaudeProc(pid, None, None, None) for pid in (101, 102)}
        with mock.patch.object(
            r, "scan_claude_processes", return_value=procs
        ), mock.patch.object(
            r, "companion_managed_pids", return_value=set()
        ), mock.patch.object(
            r, "process_elevation", return_value=False
        ):
            got = {s.session_id: s for s in r.current_live(self.conf)}
            main_only = {s.session_id for s in r.current_live(None)}
        self.assertEqual(got[SID_A].source_home, self.main)
        self.assertEqual(got[SID_B].source_home, self.cfg)
        self.assertEqual(main_only, {SID_A})  # 設定なしなら既定の置き場だけ
        st = r.empty_state()
        r.record_tick(st, list(got.values()), "run1", 1000)
        self.assertEqual(st["sessions"][SID_B]["source_home"], self.cfg)
        self.assertEqual(
            r.record_projects_dir(st["sessions"][SID_B]),
            os.path.join(self.cfg, "projects"),
        )
        # 置き場を持たない古い記録は既定の置き場の projects を見る
        self.assertEqual(
            r.record_projects_dir({"session_id": SID_C}),
            os.path.join(self.main, "projects"),
        )

    def test_registered_looks_in_trial_home(self):
        """台帳へ取り込む前の登録待ちは、別口座の置き場の sessions/<pid>.json も見る。"""
        pid = os.getpid()
        with open(
            os.path.join(self.cfg, "sessions", f"{pid}.json"), "w", encoding="utf-8"
        ) as f:
            json.dump({"pid": pid, "sessionId": SID_A}, f)
        self.assertFalse(r._registered(pid, [self.main]))
        self.assertTrue(r._registered(pid, r.claude_homes(self.conf)))

    def test_offer_skips_main_home_record_of_trial_role(self):
        """常駐が画面を出すかの判定も、別口座の作業場の既定の置き場の会話は候補にしない。"""
        st = r.empty_state()
        r.record_tick(st, [live(SID_A, cwd=self.trial_cwd)], "run1", 1000, "1:111")
        r.record_tick(st, [], "run2", 9000, "1:222")
        logon = r.LogonInfo("1:222", 8900)
        # 陽性対照: 絞り込みの前は前回分としてチェックされる
        cands, _, _ = r.classify(st, set(), 9000, logon)
        self.assertTrue(any(c.checked for c in cands))
        # 絞り込みが外れて画面を出す道へ進んでも、本物の記録の置き場へは書かない
        with mock.patch.object(r, "save_json"), mock.patch.object(
            r, "DATA_DIR", self.tmp.name
        ):
            offered = r.maybe_offer_restore(st, set(), 9000, logon)
        self.assertFalse(offered)
        self.assertEqual(st["offered_runs"], [])

    def test_trial_tab_env_restores_inherited_trial_home(self):
        """resumer が別口座の HOME を継いでいても、既定の置き場のタブには既定の HOME を渡す。"""
        with mock.patch.dict(os.environ, {"HOME": self.home, "USERPROFILE": self.home}):
            r.launch(
                [self.item(SID_B, "F:\\dev\\other")],
                running_ids=set(),
                running_names=set(),
            )
        cmd, kw = self.popen[0]
        self.assertEqual(cmd[0], "wt.exe")
        self.assertNotEqual(kw["env"]["USERPROFILE"], self.home)

    def test_companion_trial_refusal_falls_back(self):
        """連携アプリが別口座の作業場を断った文は、起こす前の断り（従来の道へ戻す）とみなす。"""
        for msg in (
            "試用の役 sample-role は、別セッション・昇格の違い・制限つきの起動では起こせません。",
            "試用の口座の設定 C:\\x\\.claude.json がありません。",
        ):
            self.assertTrue(any(w in msg for w in r.COMPANION_SAFE_REFUSALS), msg)


class TestFormatChangeWarning(unittest.TestCase):
    """内部ファイルの形が変わって記録が黙って空になる兆しを、ログへ1度だけ出す。"""

    NOW = 10_000.0

    def setUp(self):
        p = mock.patch.object(r, "_format_warned", False)
        p.start()
        self.addCleanup(p.stop)

    def proc(self, pid, age=600, argv=None):
        return r.ClaudeProc(pid, self.NOW - age, argv, None)

    def test_warns_once_when_nothing_recorded(self):
        procs = {7: self.proc(7, argv=["claude.exe"])}
        with self.assertLogs(r.log, level="WARNING") as cm:
            self.assertTrue(r.warn_if_format_changed([], procs, [], self.NOW))
        self.assertIn("形が変わった恐れ", cm.output[0])
        self.assertIn("7", cm.output[0])
        # 2回目は出さない（毎分のログを埋めない）
        self.assertFalse(r.warn_if_format_changed([], procs, [], self.NOW))

    def test_no_warning_when_some_recorded(self):
        live = [r.LiveSession(session_id=SID_A, pid=8, proc_start=None, cwd="C:\\w")]
        procs = {7: self.proc(7), 8: self.proc(8)}
        self.assertFalse(r.warn_if_format_changed([], procs, live, self.NOW))

    def test_ignores_print_young_and_noninteractive(self):
        procs = {
            1: self.proc(1, argv=["claude.exe", "-p", "hi"]),  # 非対話
            2: self.proc(2, age=30),  # 起きた直後
            3: r.ClaudeProc(3, None, None, None),  # 起動時刻が読めない
            4: self.proc(4),  # 記録では非対話
        }
        records = [{"pid": 4, "sessionId": SID_A, "kind": "sdk"}]
        self.assertEqual(r.unrecorded_claude_pids(records, procs, [], self.NOW), [])
        self.assertFalse(r.warn_if_format_changed(records, procs, [], self.NOW))

    def test_warns_when_only_resume_cmdline_sessions_are_live(self):
        # 復元を経た --resume 付きのものだけ拾えて、json で照らせないときも警告する
        procs = {
            8: r.ClaudeProc(
                8, self.NOW - 600, ["claude.exe", "--resume", SID_A], "C:\\w"
            ),
            9: self.proc(9, argv=["claude.exe"]),
        }
        live = r.live_sessions([], procs, tempfile.gettempdir())
        self.assertEqual([(s.pid, s.source) for s in live], [(8, "cmdline")])
        self.assertEqual(r.unrecorded_claude_pids([], procs, live, self.NOW), [9])
        with self.assertLogs(r.log, level="WARNING") as cm:
            self.assertTrue(r.warn_if_format_changed([], procs, live, self.NOW))
        self.assertIn("pid: 9", cm.output[0])

    def test_counts_record_whose_proc_start_unit_changed(self):
        # procStart の単位が変わって照らせない記録は、live_sessions で落ち、記録できなかったものとして数える
        procs = {5: self.proc(5, argv=["claude.exe"])}
        ms = int(
            (self.NOW - 600) * 1000
        )  # FILETIME ではなくミリ秒の UNIX 時刻になった想定
        records = [{"pid": 5, "sessionId": SID_A, "procStart": ms, "cwd": "C:\\w"}]
        live = r.live_sessions(records, procs, tempfile.gettempdir())
        self.assertEqual(live, [])
        self.assertEqual(r.unrecorded_claude_pids(records, procs, live, self.NOW), [5])

    def test_watch_failure_does_not_stop_recording(self):
        procs = {5: self.proc(5)}
        with mock.patch.object(
            r, "scan_claude_processes", return_value=procs
        ), mock.patch.object(
            r, "read_session_files", return_value=[]
        ), mock.patch.object(
            r, "companion_managed_pids", return_value=set()
        ), mock.patch.object(
            r, "process_win_sessions", return_value={}
        ), mock.patch.object(
            r, "warn_if_format_changed", side_effect=RuntimeError("壊れた")
        ), self.assertLogs(
            r.log, level="ERROR"
        ):
            self.assertEqual(r.current_live(None), [])


class TestLogonTaskPlace(unittest.TestCase):
    """ログオン時の常駐のタスクの置き場（\\session-resumer\\）と、以前の版の場所の移し替え。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.calls = []
        # 登録されているタスク（以前の版の場所に1つ）
        self.tasks = {r.LEGACY_LOGON_TASKS[0]}
        self.fail_create = False
        # 在るのに外せないタスク（アクセス拒否の真似）
        self.undeletable = set()

        def fake_schtasks(args):
            name = args[args.index("/tn") + 1]
            if args[0] == "/query":
                if name not in self.tasks:
                    raise r.LaunchError("指定されたファイルが見つかりません")
                return
            self.calls.append(list(args))
            if args[0] == "/create":
                if self.fail_create:
                    raise r.LaunchError("アクセスが拒否されました")
                self.tasks.add(name)
            elif args[0] == "/delete":
                if name not in self.tasks:
                    raise r.LaunchError("指定されたファイルが見つかりません")
                if name in self.undeletable:
                    raise r.LaunchError("アクセスが拒否されました")
                self.tasks.discard(name)

        def fake_shortcut(link, *a):
            open(link, "w").close()

        self.patches = [
            mock.patch.object(r, "_schtasks", side_effect=fake_schtasks),
            mock.patch.object(r, "DATA_DIR", self.tmp.name),
            mock.patch.object(r, "special_folder", return_value=self.tmp.name),
            mock.patch.object(r, "create_shortcut", side_effect=fake_shortcut),
            mock.patch.object(r, "pythonw_exe", return_value="C:\\py\\pythonw.exe"),
            mock.patch.object(r, "find_claude_exe", return_value="C:\\c\\claude.exe"),
            mock.patch.object(r, "_current_user_name", return_value="PC\\user"),
            mock.patch.object(r.subprocess, "Popen"),
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def test_new_place_is_not_claude_folder(self):
        self.assertTrue(r.LOGON_TASK.startswith("\\session-resumer\\"))
        self.assertNotIn(r.LOGON_TASK, r.LEGACY_LOGON_TASKS)

    def test_install_registers_new_then_removes_legacy(self):
        """新しい場所へ登録できてから、以前の版の場所のタスクを外す（順を守る）。"""
        r.install()
        ops = [(c[0], c[c.index("/tn") + 1]) for c in self.calls]
        self.assertEqual(
            ops,
            [("/create", r.LOGON_TASK), ("/delete", r.LEGACY_LOGON_TASKS[0])],
        )
        self.assertEqual(self.tasks, {r.LOGON_TASK})

    def test_install_keeps_legacy_when_new_registration_fails(self):
        """新しい場所へ登録できなければ、以前の版のタスクは残す（ログオン時の起動を失わない）。"""
        self.fail_create = True
        r.install()
        self.assertIn(r.LEGACY_LOGON_TASKS[0], self.tasks)
        self.assertFalse(any(c[0] == "/delete" for c in self.calls))
        # 代わりにスタートアップのショートカットで起こす
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, r.STARTUP_LINK)))

    def test_install_reports_legacy_that_cannot_be_removed(self):
        """以前の版のタスクが在るのに外せなければ、黙らずに知らせる。"""
        self.undeletable.add(r.LEGACY_LOGON_TASKS[0])
        self.assertEqual(r.install(), 0)
        out = sys.stdout.getvalue()
        self.assertIn("以前の版のタスクを外せませんでした", out)
        self.assertNotIn("以前の版のタスクを外しました", out)

    def test_uninstall_removes_both_places(self):
        self.tasks.add(r.LOGON_TASK)
        self.assertEqual(r.uninstall(), 0)
        self.assertEqual(self.tasks, set())

    def test_uninstall_fails_loudly_when_task_cannot_be_removed(self):
        """在るのに外せないタスクがあれば、知らせて終了コードを 0 以外にする。"""
        self.tasks.add(r.LOGON_TASK)
        self.undeletable.add(r.LOGON_TASK)
        self.assertEqual(r.uninstall(), 1)
        self.assertIn("タスクを外せませんでした", sys.stdout.getvalue())
        self.assertEqual(self.tasks, {r.LOGON_TASK})

    def test_uninstall_without_tasks_is_quiet(self):
        """登録が無ければ、外す操作もせず「外しました: タスク」も出さない。"""
        self.tasks.clear()
        self.assertEqual(r.uninstall(), 0)
        self.assertNotIn("外しました: タスク", sys.stdout.getvalue())
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
