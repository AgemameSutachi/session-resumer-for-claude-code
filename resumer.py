"""Claude Code セッション復元ツール。

PC を再起動しても、直前まで開いていた Claude Code のセッションを選んで開き直せるようにする。

仕組み:
    * 常駐（daemon）が1分ごとに ``~/.claude/sessions/<pid>.json`` を読み、
      生きているセッション（ID・作業フォルダ・名前）を記録する。
      記録は ``%LOCALAPPDATA%/claude-session-resumer/state.json``。
    * 常駐が起動したとき（= ログオン時）、前回の常駐が最後に見ていたセッションのうち
      いま動いていないものがあれば、復元画面を自動で出す。
    * 復元画面では、何が復元されるか（フォルダ・最後のやりとり・権限モード）を確かめ、
      選んだものを Windows Terminal の1つの窓にタブで並べて ``claude --resume`` する。

使い方:
    pythonw resumer.py install     ログオン時の常駐とデスクトップのショートカットを登録
    pythonw resumer.py gui         復元画面を開く（WebView2。失敗したら予備の tkinter 版）
    pythonw resumer.py gui --tk    予備の tkinter 版の復元画面を開く
    python  resumer.py list        復元候補を一覧表示（確認用）
    python  resumer.py restore     前回終了時に動いていたものを画面なしで全部復元
"""

from __future__ import annotations

import argparse
import base64
import http.client
import concurrent.futures
import ctypes
import ctypes.wintypes as wt
import datetime as dt
import glob
import importlib
import json
import logging
import logging.handlers
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field

import psutil

# ---------------------------------------------------------------------------
# 定数・パス
# ---------------------------------------------------------------------------

APP_NAME = "claude-session-resumer"
APP_TITLE = "Claude セッション復元"
HERE = os.path.dirname(os.path.abspath(__file__))
CLAUDE_HOME = os.path.join(os.path.expanduser("~"), ".claude")
# 試験のときだけ CLAUDE_RESUMER_DATA_DIR で記録の置き場所を差し替えられる
DATA_DIR = os.environ.get("CLAUDE_RESUMER_DATA_DIR") or os.path.join(
    os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), APP_NAME
)
STATE_PATH = os.path.join(DATA_DIR, "state.json")
# 直前に開いたセッション（二重に開かないため）
LAUNCHED_PATH = os.path.join(DATA_DIR, "launched.json")
LOG_PATH = os.path.join(DATA_DIR, "resumer.log")

# 常駐の記録間隔（秒）
TICK_SECONDS = 60
# シャットダウン中に先に終わったセッションを「終了時に動いていた」とみなす猶予（秒）
SHUTDOWN_GRACE_SECONDS = 180
# 終了の知らせ（WM_QUERYENDSESSION）を受けて記録を止めてから、これだけ経っても
# 常駐が生きていれば、終了は取りやめられたとみなして記録を再開する（秒）。
# 取りやめの知らせ（WM_ENDSESSION の FALSE）を取りこぼしても記録が止まったままにしない
ENDING_STALE_SECONDS = 10 * 60
# 「それ以前に終了したもの」として一覧に出す期間（日）
HISTORY_DAYS = 14
# 残しておく記録の件数（新しいほうから）。時刻ではなく件数で残す（trim_records）
MAX_SESSIONS = 300
MAX_RUNS = 100
# 会話ログの末尾から読む量（バイト）
TRANSCRIPT_TAIL_BYTES = 1_500_000

# 復元時に引き継ぐ権限モード（default / auto は既定に任せるので付けない）
CARRY_PERMISSION_MODES = {"bypassPermissions", "acceptEdits", "plan", "dontAsk"}

UUID_RE = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"

log = logging.getLogger(APP_NAME)


def _import_trial_roles(name: str = "trial_roles"):
    """決めた作業場だけ別口座（別の claude の置き場）で起こす拡張（任意のモジュール）を読み込む。

    戻り値: (モジュール または None, 警告の文 または "")。
    モジュールそのものが無い（ModuleNotFoundError で名前が一致する）ときは、その機能を
    使っていないだけなので警告を出さずに None を返す。それ以外の失敗（中の依存が無い・
    壊れている）は警告の文を返す。どちらでも本体は起こす（すべての作業場を既定の口座で起こす）。
    """
    try:
        return importlib.import_module(name), ""
    except ModuleNotFoundError as e:
        if e.name == name:
            log.debug("%s が無いので、別口座の作業場は使いません", name)
            return None, ""
        return None, f"{name} を読めないのですべての作業場を既定の口座で起こします: {e}"
    except Exception as e:  # 壊れていても本体は起こす
        return None, f"{name} を読めないのですべての作業場を既定の口座で起こします: {e}"


trial_roles, TRIAL_ROLES_IMPORT_ERROR = _import_trial_roles()
if TRIAL_ROLES_IMPORT_ERROR:
    log.warning("%s", TRIAL_ROLES_IMPORT_ERROR)


def setup_logging() -> None:
    """ログを %LOCALAPPDATA% のファイルへ出す（pythonw には標準出力が無いため）。"""
    os.makedirs(DATA_DIR, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        LOG_PATH, maxBytes=1_000_000, backupCount=2, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    # 別口座の作業場の設定が読めない理由（trial_roles 側の警告）も同じログへ出す
    tr_log = logging.getLogger("trial_roles")
    tr_log.addHandler(handler)
    tr_log.setLevel(logging.INFO)
    if TRIAL_ROLES_IMPORT_ERROR:
        # import の時点ではまだログの出口が無いので、ここで改めて残す
        log.warning("%s", TRIAL_ROLES_IMPORT_ERROR)


# ---------------------------------------------------------------------------
# プロセスの確認（psutil）
# ---------------------------------------------------------------------------

ERROR_ALREADY_EXISTS = 183
CREATE_NO_WINDOW = 0x08000000
# FILETIME（1601年起点・100ns 単位）と UNIX 時刻（1970年起点・秒）の差
FILETIME_EPOCH_OFFSET = 116_444_736_000_000_000

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateMutexW.restype = wt.HANDLE
_kernel32.CreateMutexW.argtypes = [wt.LPVOID, wt.BOOL, wt.LPCWSTR]
_kernel32.GetModuleHandleW.restype = wt.HMODULE
_kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]


def filetime_to_epoch(ft: int) -> float:
    """sessions/*.json の procStart（FILETIME）を UNIX 時刻（秒）にする。"""
    return (int(ft) - FILETIME_EPOCH_OFFSET) / 10_000_000


def is_claude_cli_image(image: str | None) -> bool:
    """Claude Code の CLI 本体か（デスクトップアプリの claude.exe は除く）。

    自動更新のあと、動いている本体は ``claude.exe.old.<数字>`` に改名されるので、それも含める。
    フルパスでも名前だけでもよい。
    """
    if not image:
        return False
    low = image.lower()
    base = os.path.basename(low)
    is_cli = base == "claude.exe" or base.startswith("claude.exe.old")
    return is_cli and "\\windowsapps\\" not in low


@dataclass
class ClaudeProc:
    """動いている claude.exe 1つ。権限不足で読めない項目は None。

    実測（2026-10-05）: 起動時刻は全件取れるが、コマンドラインと作業フォルダは
    半数ほどが権限不足で読めない。
    """

    pid: int
    created: float | None  # UNIX 時刻（秒）
    argv: list[str] | None
    cwd: str | None


def _try(fn):
    try:
        return fn()
    except (psutil.Error, OSError):
        return None


def scan_claude_processes() -> dict[int, ClaudeProc]:
    """動いている Claude Code の CLI プロセスを集める（全体で1秒弱）。"""
    out = {}
    for p in psutil.process_iter(["name"]):
        if not is_claude_cli_image(p.info.get("name")):
            continue
        exe = _try(p.exe)
        if exe and not is_claude_cli_image(exe):
            continue  # デスクトップアプリ（WindowsApps 配下）
        out[p.pid] = ClaudeProc(
            p.pid, _try(p.create_time), _try(p.cmdline), _try(p.cwd)
        )
    return out


def same_process(proc: ClaudeProc | None, proc_start: int | None) -> bool:
    """記録の PID が、いまも同じ Claude Code のプロセスを指しているか。

    PID は再利用されるため（実測: 8084 が lghub_updater になっていた）、
    起動時刻（procStart）が一致することまで確かめる。
    """
    if proc is None:
        return False
    if proc_start and proc.created is not None:
        return abs(proc.created - filetime_to_epoch(proc_start)) < 0.5
    return True


class WTS_PROCESS_INFOW(ctypes.Structure):
    _fields_ = [
        ("SessionId", wt.DWORD),
        ("ProcessId", wt.DWORD),
        ("pProcessName", wt.LPWSTR),
        ("pUserSid", ctypes.c_void_p),
    ]


def process_win_sessions() -> dict[int, int]:
    """全プロセスの Windows セッション番号（pid → 番号）。

    セッション0（バックグラウンド）で動く claude は、デスクトップ側からは
    プロセスを開けない（ProcessIdToSessionId もアクセス拒否。実測15件）。
    WTSEnumerateProcesses はプロセスを開かずに一覧で返すので、これを使う。
    """
    out: dict[int, int] = {}
    try:
        wtsapi = ctypes.WinDLL("wtsapi32")
        buf = ctypes.POINTER(WTS_PROCESS_INFOW)()
        count = wt.DWORD()
        if not wtsapi.WTSEnumerateProcessesW(
            None, 0, 1, ctypes.byref(buf), ctypes.byref(count)
        ):
            return out
        try:
            for i in range(count.value):
                out[int(buf[i].ProcessId)] = int(buf[i].SessionId)
        finally:
            wtsapi.WTSFreeMemory(buf)
    except (OSError, AttributeError, ValueError):
        log.warning("Windows のセッション番号を取れませんでした")
    return out


# ---------------------------------------------------------------------------
# 常駐自身の設定（config.json）と連携アプリの有効・無効
# ---------------------------------------------------------------------------
# 連携アプリ（セッションを起こして管理する別のアプリ。HTTP で resume を受け付ける）は
# 任意の機能。常駐自身の設定ファイルに次の形で書いたときだけ有効になる:
#   {"companion": {"settings": "<連携アプリの settings.json の絶対パス>",
#                  "registry": "<連携アプリの台帳 launched.json の絶対パス>（任意）",
#                  "url": "http://127.0.0.1:5002"（任意）}}
# companion.settings が無い・空・設定ファイルが無い・壊れているときは無効で、
# 従来の開き方だけで復元する。設定は呼ぶたびに読む（書き換えは次の記録・復元から効く）
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
# 設定ファイルの置き場を差し替える環境変数（試験・別の置き場用）
CONFIG_ENV = "CLAUDE_RESUMER_CONFIG"
# 連携アプリの URL も settings の port も無いときのポート
COMPANION_DEFAULT_PORT = 5002
# 一度知らせたこと（設定が壊れている・連携が無効）。毎分の記録でログを埋めないため
_config_notes: set = set()


def _note_once(key, level: int, msg: str, *args) -> None:
    """同じ知らせをプロセスごとに1回だけログに出す。"""
    if key in _config_notes:
        return
    _config_notes.add(key)
    log.log(level, msg, *args)


def config_path() -> str:
    """常駐自身の設定ファイルのパス（環境変数 CLAUDE_RESUMER_CONFIG があればそちら）。"""
    return os.environ.get(CONFIG_ENV) or CONFIG_PATH


def load_config() -> dict:
    """常駐自身の設定ファイルを読む。無ければ空の dict。

    JSON として壊れている・オブジェクトでない・読めないときは、警告を1回だけ出して
    空の dict を返す（設定が無いときと同じく従来の開き方だけで動く）。
    メモ帳で保存した BOM 付きの UTF-8 も読めるようにする。
    """
    path = config_path()
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except ValueError as e:
        _note_once(
            ("broken", path),
            logging.WARNING,
            "設定ファイルが JSON として壊れているため使いません（%s）: %s",
            path,
            e,
        )
        return {}
    except OSError as e:
        _note_once(
            ("unreadable", path),
            logging.WARNING,
            "設定ファイルを読めないため使いません（%s）: %s",
            path,
            e,
        )
        return {}
    if not isinstance(data, dict):
        _note_once(
            ("broken", path),
            logging.WARNING,
            "設定ファイルの中身が JSON のオブジェクトではないため使いません（%s）",
            path,
        )
        return {}
    return data


def _expand_path(value: str) -> str:
    """~ と環境変数を展開して絶対パスにする（空ならそのまま空）。"""
    if not value:
        return ""
    return os.path.abspath(os.path.expandvars(os.path.expanduser(value)))


def companion_config() -> dict[str, str]:
    """連携アプリの設定（settings・registry・url。無いものは空文字）を、呼ぶたびに読む。

    settings と registry は ~ と環境変数を展開した絶対パス。settings が空なら連携は無効。
    """
    comp = load_config().get("companion")
    if not isinstance(comp, dict):
        comp = {}
    out = {}
    for key in ("settings", "registry", "url"):
        value = comp.get(key)
        out[key] = value.strip() if isinstance(value, str) else ""
    out["settings"] = _expand_path(out["settings"])
    out["registry"] = _expand_path(out["registry"])
    if not out["settings"]:
        _note_once(
            "companion-off",
            logging.INFO,
            "連携アプリは設定されていません（従来の開き方だけで復元します）",
        )
    elif not out["registry"]:
        _note_once(
            "companion-no-registry",
            logging.INFO,
            "連携アプリの台帳（companion.registry）が設定されていないので、連携アプリが"
            "以後に記録するものを見分けません（それらはタブで開き、台帳へは戻しません）",
        )
    if out["url"] and not out["url"].lower().startswith(("http://", "https://")):
        # 書き忘れると URL の種類の誤りになり、ログには「応答しなかった」としか出ないため
        _note_once(
            "companion-url-scheme",
            logging.WARNING,
            "連携アプリの url は http:// か https:// から書いてください（いまの値: %s）",
            out["url"],
        )
    return out


def companion_enabled() -> bool:
    """連携アプリが設定で有効になっているか（companion.settings が空でない）。"""
    return bool(companion_config()["settings"])


def companion_settings(path: str | None = None) -> dict:
    """連携アプリの settings.json の中身（無効・読めない・dict でないときは空の dict）。

    path を渡せばそれを読む（呼び出し側が読んだ設定と同じ回の値を使うため）。
    """
    if path is None:
        path = companion_config()["settings"]
    if not path:
        return {}
    settings = load_json(path, {})
    return settings if isinstance(settings, dict) else {}


def companion_managed_pids(procs: dict[int, "ClaudeProc"]) -> set[int]:
    """連携アプリの台帳に載っている（＝連携アプリが起こして管理している）pid。

    台帳の置き場は設定の companion.registry。連携が無効・台帳の指定が無いときは空集合。
    台帳の開始時刻と実プロセスの開始時刻が合うものだけ（pid の再利用を見分ける。
    連携アプリと同じく2秒まで許す）。
    """
    conf = companion_config()
    if not conf["settings"] or not conf["registry"]:
        return set()
    # 他のアプリのファイルなので、壊れていても毎分の記録全体を巻き込まないようにする。
    # 開始時刻が無い・数値でないものは、連携アプリと同じく管理外とみなす
    data = load_json(conf["registry"], {})
    out = set()
    for key, entry in data.items() if isinstance(data, dict) else []:
        pid = _to_int(key)
        proc = procs.get(pid) if pid else None
        if not proc or not isinstance(entry, dict) or proc.created is None:
            continue
        try:
            ct = float(entry.get("create_time"))
        except (TypeError, ValueError):
            continue
        if abs(proc.created - ct) <= 2.0:
            out.add(pid)
    return out


class _SidAndAttributes(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wt.DWORD)]


def process_elevation(pid: int) -> bool | None:
    """プロセスが管理者の権限で動いているか（True/False。読めなければ None）。

    トークンのグループに Administrators が「有効」な形で入っているかで判定する。
    復旧のとき権限（管理者／通常）を引き継ぐために、毎分の記録で取っておく。
    通常の権限からは、昇格したプロセスやセッション0のプロセスは開けないことがあり、
    そのときは None。
    """
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32.OpenProcess.restype = wt.HANDLE
    try:
        handle = kernel32.OpenProcess(
            0x1000, False, int(pid)
        )  # QUERY_LIMITED_INFORMATION
    except (TypeError, ValueError, OverflowError, ctypes.ArgumentError):
        return None
    if not handle:
        return None
    token = wt.HANDLE()
    admin_sid = ctypes.c_void_p()
    try:
        if not advapi32.OpenProcessToken(handle, 0x0008, ctypes.byref(token)):
            # 読めなければ分からない（None）。「アクセス拒否なら昇格」とみなす案は、この PC
            # では通常の権限からも同じ利用者の昇格したプロセスのトークンを読めて（PowerToys・
            # タスクマネージャーで True と判定できた）、拒否されるのは別の利用者のプロセスだけ
            # だったので採らない（実測）
            return None
        needed = wt.DWORD()
        advapi32.GetTokenInformation(token, 2, None, 0, ctypes.byref(needed))
        if not needed.value:
            return None
        buffer = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(
            token, 2, buffer, needed, ctypes.byref(needed)
        ):
            return None
        if not advapi32.ConvertStringSidToSidW("S-1-5-32-544", ctypes.byref(admin_sid)):
            return None
        count = wt.DWORD.from_buffer(buffer).value
        offset = ctypes.sizeof(ctypes.c_void_p)
        groups = (_SidAndAttributes * count).from_buffer(buffer, offset)
        for group in groups:
            if group.Sid and advapi32.EqualSid(ctypes.c_void_p(group.Sid), admin_sid):
                # 有効（0x4）で、拒否専用（0x10）でないときだけ管理者
                return bool(group.Attributes & 0x4) and not (group.Attributes & 0x10)
        return False
    except Exception:  # ctypes の引数の誤りなども含め、毎分の記録ごと落とさない
        return None
    finally:
        if admin_sid:
            kernel32.LocalFree(admin_sid)
        if token:
            kernel32.CloseHandle(token)
        kernel32.CloseHandle(handle)


def single_instance(name: str):
    """名前付きミューテックスで多重起動を防ぐ。既に動いていれば None を返す。"""
    h = _kernel32.CreateMutexW(None, False, f"Local\\{APP_NAME}-{name}")
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        return None
    return h  # 呼び出し側が保持し続けることでロックを維持する


def release_instance(handle) -> None:
    """single_instance で得たロックを手放す（同じものをもう一度開けるようにする）。"""
    _kernel32.CloseHandle(handle)


# ---------------------------------------------------------------------------
# 生きているセッションの検出
# ---------------------------------------------------------------------------


@dataclass
class LiveSession:
    """いま動いているセッション1つ。"""

    session_id: str
    pid: int
    proc_start: int | None
    cwd: str
    name: str = ""
    name_source: str = ""
    version: str = ""
    flags: list[str] = field(default_factory=list)
    source: str = "sessions-json"
    # Windows のセッション番号（0 = 画面のないバックグラウンド、1 = デスクトップ）
    win_session: int | None = None
    # 連携アプリが起こして管理していたか（設定の companion.registry）
    managed: bool = False
    # 管理者の権限で動いていたか（True/False。読めなければ None）。復旧のとき引き継ぐ
    elevated: bool | None = None
    # 記録（sessions/*.json）を見つけた claude の置き場（空＝既定の置き場。別口座の作業場は別口座の置き場）
    source_home: str = ""


def read_session_files(sessions_dir: str) -> list[dict]:
    """~/.claude/sessions/*.json を読む。壊れているものは飛ばす。"""
    out = []
    for path in glob.glob(os.path.join(sessions_dir, "*.json")):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        # pid が数値でない壊れかけの記録が1つあるだけで毎分の記録全体が止まらないよう、ここで捨てる
        if (
            isinstance(data, dict)
            and data.get("sessionId")
            and _to_int(data.get("pid"))
        ):
            out.append(data)
    return out


# read_session_files で読んだ記録に、見つけた置き場を添えるキー（claude 自身は使わない名前）
SOURCE_HOME_KEY = "_resumer_source_home"


def load_trial_conf():
    """別口座の作業場の設定を読む（1回の処理の先頭で1度だけ呼ぶ。None＝別口座の作業場なし）。"""
    return trial_roles.load() if trial_roles else None


def claude_homes(conf) -> list[str]:
    """生きているセッションと会話の記録を探す claude の置き場（既定の置き場が先・別口座があれば後ろ）。

    既定の置き場は CLAUDE_HOME（試験で差し替えられるように trial_roles.MAIN_HOME ではなくこちら）。
    """
    homes = [CLAUDE_HOME]
    if trial_roles:
        homes += [h for h in trial_roles.extra_homes(conf) if h not in homes]
    return homes


def record_home(rec: dict) -> str:
    """記録の会話がある claude の置き場（置き場を持たない古い記録は既定の置き場）。"""
    return rec.get("source_home") or CLAUDE_HOME


def record_projects_dir(rec: dict) -> str:
    """記録の会話ログ（projects）の置き場。read_transcript に渡す。"""
    return os.path.join(record_home(rec), "projects")


def resumable_here(rec: dict, conf) -> bool:
    """その記録を、いまの設定で再開してよいか（trial_roles.record_allowed）。

    別口座の作業場は別口座の置き場の会話だけ、ほかの作業場は既定の置き場の会話だけを再開する。
    再開の候補にだけかける（生きているセッションの判定にかけると、動いている別口座の
    セッションが見えず同じ作業場をもう1つ起こしてしまう）。
    """
    if not trial_roles or not conf:
        # 別口座の作業場が無い（roles を空に戻した・trial_roles や設定が読めない）ときは既定の置き場の
        # 会話だけ。別口座の置き場で話していた会話を、既定の口座で --resume して失敗させない
        # （record_allowed は conf が無いと置き場を見ない。評価2周目の中）
        return _same_dir(record_home(rec), CLAUDE_HOME)
    return trial_roles.record_allowed(rec.get("cwd"), record_home(rec), conf)


def _same_dir(a: str, b: str) -> bool:
    """2つのフォルダの書き方が同じ場所を指すか（区切り・大文字小文字・末尾の区切りをそろえる）。"""
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(
        os.path.normpath(b)
    )


def _to_int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


# 復元時にそのまま引き継ぐ、値を1つとる引数
CARRY_VALUE_FLAGS = ("--permission-mode", "--model")


def parse_argv(argv: list[str]) -> dict:
    """claude の起動引数から、セッション ID・名前・引き継ぐ引数を取り出す。

    ``--`` より後ろは最初の依頼文なので読まない（復元で同じ依頼を二重に送らないため）。
    """
    out = {"session_id": "", "name": "", "flags": [], "print": False}
    args = list(argv[1:])
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            break
        if a.startswith("--") and "=" in a:
            key, val = a.split("=", 1)
            step = 1
        else:
            key = a
            val = args[i + 1] if i + 1 < len(args) else ""
            step = 2
        if key in ("-r", "--resume") and re.fullmatch(UUID_RE, val):
            out["session_id"] = val.lower()
        elif key in ("-n", "--name") and val:
            out["name"] = val
        elif key in CARRY_VALUE_FLAGS and val:
            out["flags"] += [key, val]
        else:
            if key == "--dangerously-skip-permissions":
                out["flags"].append(key)
            elif key in ("-p", "--print"):
                out["print"] = True
            step = 1
        i += step
    return out


def live_sessions(
    records: list[dict], procs: dict[int, ClaudeProc], projects_dir: str
) -> list[LiveSession]:
    """セッション記録とプロセス一覧から、いま動いている対話セッションを組み立てる。

    * sessions/*.json があるもの: PID と起動時刻が一致すれば生きている。
      コマンドラインが読めれば、起動時の引数（権限モード等）も引き継ぐ。
    * json を書かない古い版（``--resume <ID>`` 付きで起動）: コマンドラインから拾う。
    """
    live = []
    used = set()
    for r in records:
        if r.get("kind", "interactive") != "interactive":
            continue  # claude -p などの非対話は復元対象外
        pid = int(r["pid"])
        if pid in used:
            continue  # 同じ pid の生きた記録が2つの置き場にあれば先（既定の置き場）だけ
        proc = procs.get(pid)
        if not same_process(proc, _to_int(r.get("procStart"))):
            continue
        used.add(pid)
        live.append(
            LiveSession(
                session_id=r["sessionId"],
                pid=pid,
                proc_start=_to_int(r.get("procStart")),
                cwd=r.get("cwd") or proc.cwd or "",
                name=r.get("name") or "",
                name_source=r.get("nameSource") or "",
                version=r.get("version") or "",
                flags=parse_argv(proc.argv)["flags"] if proc.argv else [],
                source_home=r.get(SOURCE_HOME_KEY) or "",
            )
        )
    known = {s.session_id for s in live}
    for pid, proc in procs.items():
        if pid in used or not proc.argv:
            continue
        a = parse_argv(proc.argv)
        if not a["session_id"] or a["print"] or a["session_id"] in known:
            continue
        cwd = proc.cwd or read_transcript(a["session_id"], projects_dir).cwd
        if not cwd:
            continue  # 作業フォルダが分からないと復元できない
        live.append(
            LiveSession(
                session_id=a["session_id"],
                pid=pid,
                proc_start=None,
                cwd=cwd,
                name=a["name"],
                name_source="user" if a["name"] else "",
                flags=a["flags"],
                source="cmdline",
            )
        )
    return live


# ---------------------------------------------------------------------------
# 会話ログ（復元前に「何が復元されるか」を見せるため）
# ---------------------------------------------------------------------------


@dataclass
class TranscriptInfo:
    """会話ログから読み取った、復元画面に出す情報。"""

    path: str | None = None
    title: str = ""
    cwd: str = ""
    permission_mode: str = ""
    last_user: str = ""
    last_assistant: str = ""
    last_time: float | None = None  # epoch 秒


def scan_transcript_entries(projects_dir: str) -> dict[str, tuple[str, float, int]]:
    """会話ログの置き場を1回だけ走査し、セッション ID（小文字）→ (パス, 更新時刻, 大きさ)。

    ``projects/*/<ID>.jsonl`` を探すのを ID ごとに glob すると、1件ごとに全フォルダを
    lstat するため、行が数千あると画面の準備に数分かかった（2026-11-28 の実測で 160 秒）。
    glob と同じく、名前が「.」で始まるフォルダ・ファイルは見ない。読めない項目（行き先の
    無いジャンクション等）は1つずつ飛ばす（1つのために表全体を空にしない）。Windows の
    glob は大小を区別しないので、ID は小文字にそろえて引く。同じ ID が複数のフォルダに
    あれば、今までと同じく更新時刻の新しいほうを採る。更新時刻と大きさは走査で取れる
    （Windows ではフォルダの一覧に入っている）ので、読んだ結果の控えの鍵に使う。
    """
    table: dict[str, tuple[str, float, int]] = {}
    try:
        top = list(os.scandir(projects_dir))
    except OSError:
        return {}
    for d in top:
        if d.name.startswith("."):
            continue
        try:
            if not d.is_dir():
                continue
            entries = list(os.scandir(d.path))
        except OSError:
            continue  # 読めない・走査の途中で消えたフォルダは飛ばす
        for e in entries:
            name = e.name
            if name.startswith(".") or not name.lower().endswith(".jsonl"):
                continue
            try:
                if not e.is_file():
                    continue
                st = e.stat()
            except OSError:
                continue
            key = name[: -len(".jsonl")].lower()
            old = table.get(key)
            if old is None or st.st_mtime > old[1]:
                table[key] = (e.path, st.st_mtime, st.st_size)
    return table


def scan_transcripts(projects_dir: str) -> dict[str, str]:
    """セッション ID（小文字）→ 会話ログのパスの表（scan_transcript_entries のパスだけ）。"""
    return {k: v[0] for k, v in scan_transcript_entries(projects_dir).items()}


class TranscriptIndex:
    """会話ログの場所の表（置き場ごとに1回だけ走査する）。

    復元画面は1回の読み込み（reload）ごと・過去分を開くごとに作り直す（新しく書かれた
    会話ログを拾うため）。list・restore のコマンドは1回の実行で1つ作る。
    scan: 置き場 → {ID（小文字）: (パス, 更新時刻, 大きさ)}（試験で差し替える）。
    """

    def __init__(self, scan=None):
        self._scan = scan or scan_transcript_entries
        self._tables: dict[str, dict[str, tuple[str, float, int]]] = {}

    def table(self, projects_dir: str) -> dict[str, tuple[str, float, int]]:
        key = os.path.normcase(os.path.abspath(projects_dir))
        t = self._tables.get(key)
        if t is None:
            t = self._tables[key] = self._scan(projects_dir)
        return t

    def entry(self, session_id: str, projects_dir: str):
        """(パス, 更新時刻, 大きさ)。無ければ None。"""
        return self.table(projects_dir).get(session_id.lower())

    def find(self, session_id: str, projects_dir: str) -> str | None:
        e = self.entry(session_id, projects_dir)
        return e[0] if e else None


def find_transcript(
    session_id: str, projects_dir: str, index: TranscriptIndex | None = None
) -> str | None:
    """会話ログ（projects/<フォルダ>/<ID>.jsonl）の場所を探す。

    index（会話ログの場所の表）があれば、それを引く。無ければ今までどおり glob で探す
    （1件だけ探すとき）。
    """
    if index is not None:
        return index.find(session_id, projects_dir)
    hits = glob.glob(os.path.join(projects_dir, "*", f"{session_id}.jsonl"))
    if not hits:
        return None
    return max(hits, key=os.path.getmtime)


def _text_of(content) -> str:
    """message.content（文字列またはブロックの配列）から本文の文字列を取り出す。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            b.get("text", "")
            for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        ]
        return "\n".join(p for p in parts if p)
    return ""


def _is_human_text(text: str) -> bool:
    """人（または人の代わりに送る道具）が打った本文か。システムの差し込みは除く。"""
    t = text.lstrip()
    if not t:
        return False
    return not t.startswith(
        (
            "<command-",
            "<local-command",
            "<system-reminder",
            "<task-notification",
            # Esc で中断すると本線に残る印（実際の会話ログで確認）。依頼そのものではない
            "[Request interrupted by user",
        )
    )


def parse_transcript_lines(lines: list[str]) -> TranscriptInfo:
    """会話ログの行（JSONL）から、題名・最後のやりとり・権限モードを取り出す。"""
    info = TranscriptInfo()
    last_prompt = ""
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        t = d.get("type")
        if t == "custom-title" and d.get("customTitle"):
            info.title = d["customTitle"]
        elif t == "last-prompt" and d.get("lastPrompt"):
            last_prompt = d["lastPrompt"]
        elif t == "permission-mode" and d.get("permissionMode"):
            info.permission_mode = d["permissionMode"]
        elif t in ("user", "assistant"):
            if d.get("cwd"):
                info.cwd = d["cwd"]
            ts = d.get("timestamp")
            if ts:
                try:
                    info.last_time = dt.datetime.fromisoformat(
                        ts.replace("Z", "+00:00")
                    ).timestamp()
                except ValueError:
                    pass
            if d.get("isMeta") or d.get("isSidechain"):
                continue
            text = _text_of((d.get("message") or {}).get("content"))
            if t == "user" and _is_human_text(text):
                info.last_user = text
            elif t == "assistant" and text.strip():
                info.last_assistant = text
    if not info.last_user:
        # 末尾に人の依頼が無い（道具の結果や他のセッションからの連絡だけが続いた）ときは、
        # Claude Code 自身が残す「最後に打った依頼」で埋める
        info.last_user = last_prompt
    return info


def read_transcript(
    session_id: str, projects_dir: str, index: TranscriptIndex | None = None
) -> TranscriptInfo:
    """会話ログの末尾を読んで TranscriptInfo を返す。無ければ path=None。

    index: 会話ログの場所の表（省略可。省略すると glob で探す）。
    """
    path = find_transcript(session_id, projects_dir, index)
    if not path:
        return TranscriptInfo()
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size > TRANSCRIPT_TAIL_BYTES:
                f.seek(size - TRANSCRIPT_TAIL_BYTES)
                f.readline()  # 途中から読んだ1行目は欠けているので捨てる
            raw = f.read()
    except OSError:
        return TranscriptInfo(path=path)
    info = parse_transcript_lines(raw.decode("utf-8", "replace").splitlines())
    info.path = path
    if info.last_time is None:
        try:
            info.last_time = os.path.getmtime(path)
        except OSError:
            pass  # 読んだ直後に消えた
    return info


# 本物の read_transcript（復元画面は、これが差し替えられていないときだけ、会話ログの
# 末尾を要る行だけ遅れて読む。試験・試しの台本の差し替えは今までどおり全行で呼ぶ）
REAL_READ_TRANSCRIPT = read_transcript


# ---------------------------------------------------------------------------
# 状態ファイル
# ---------------------------------------------------------------------------


def load_json(path: str, default):
    """小さな補助ファイル用。読めなければ既定値を返す。"""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


class StateUnavailable(Exception):
    """状態ファイルが（ロックなどで）いまは読めない。中身が壊れているのとは別。"""


def load_state(path: str | None = None, retries: int = 3, wait: float = 1.0) -> dict:
    """状態ファイルを読む。

    * 無ければ空から始める。
    * 中身が壊れていれば、元のファイルを ``.bak-<時刻>`` に複製してから空で始める
      （45日分の記録を黙って捨てないため）。
    * 読めない（バックアップソフトなどが掴んでいる）ときは数回やり直し、それでも駄目なら
      StateUnavailable を投げる。空で始めると、ロックが外れた最初の保存で記録を
      上書きしてしまうため（複製も同じロックで失敗する）。
    """
    path = path or STATE_PATH
    if not os.path.exists(path):
        return empty_state()
    err: Exception | None = None
    for i in range(retries):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
            err = ValueError("中身が辞書ではありません")
            break
        except ValueError as e:  # 壊れている。やり直しても同じ
            err = e
            break
        except OSError as e:
            if i + 1 < retries:
                time.sleep(wait)
            else:
                raise StateUnavailable(f"状態ファイルを読めません: {e}") from e
    bak = f"{path}.bak-{dt.datetime.now():%Y%m%d-%H%M%S}"
    try:
        shutil.copy2(path, bak)
    except OSError as e:
        raise StateUnavailable(
            f"状態ファイルが壊れていて、複製もできません: {err} / {e}"
        ) from e
    log.error("状態ファイルが壊れています（%s）。%s に複製して空から始めます", err, bak)
    return empty_state()


def save_json(path: str, data, retries: int = 3, wait: float = 0.5) -> None:
    """途中で落ちても壊れないよう、一時ファイルに書いてから置き換える。

    置き換え先を他のプロセスが開いていると Windows では拒否されるので、数回やり直す。
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    for i in range(retries):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if i + 1 == retries:
                raise
            time.sleep(wait)


def empty_state() -> dict:
    # runs: 常駐の ID → {"first_tick": 最初に記録した時刻,
    #                    "last_tick": 最後に記録した時刻,
    #                    "last_live": セッションが1件以上動いていた最後の時刻,
    #                    "logon": ログオンの識別値}
    return {"current_run": None, "runs": {}, "sessions": {}, "offered_runs": []}


def record_tick(
    state: dict,
    live: list[LiveSession],
    run_id: str,
    now: float,
    logon_key: str | None = None,
) -> dict:
    """生きているセッションを状態に書き込む（1 tick 分）。古い記録は捨てる。

    logon_key は、この常駐が動いているログオンの識別値（current_logon().key）。
    """
    sessions = state.setdefault("sessions", {})
    for s in live:
        rec = sessions.get(s.session_id) or {"first_seen": now}
        rec.update(
            {
                "session_id": s.session_id,
                "pid": s.pid,
                "proc_start": s.proc_start,
                "cwd": s.cwd or rec.get("cwd", ""),
                "name": s.name or rec.get("name", ""),
                "name_source": s.name_source or rec.get("name_source", ""),
                "version": s.version,
                "flags": s.flags or rec.get("flags", []),
                "source": s.source,
                "win_session": (
                    s.win_session
                    if s.win_session is not None
                    else rec.get("win_session")
                ),
                # 同じプロセスで一度「管理」と見たら、そのプロセスの間は引き継ぐ
                # （台帳が一時的に読めなかった回に、管理外へ書き換えないため）
                "managed": s.managed
                or bool(rec.get("managed") and rec.get("pid") == s.pid),
                # 読めなかった回（None）は、同じプロセスの間は前の値を残す
                "elevated": (
                    s.elevated
                    if s.elevated is not None
                    else (rec.get("elevated") if rec.get("pid") == s.pid else None)
                ),
                "run_id": run_id,
                "last_seen": now,
                # 会話のある置き場（別口座の作業場は別口座の置き場。空は既定の置き場）
                "source_home": s.source_home,
            }
        )
        sessions[s.session_id] = rec
    runs = state.setdefault("runs", {})
    run = runs.setdefault(
        run_id, {"first_tick": now, "last_tick": now, "last_live": None}
    )
    run["last_tick"] = now
    # 記録した回数。常駐が動いた長さを、時計ではなく回数で測るため（時計が大きく
    # 補正されても「すぐ終わった常駐」を取り違えない）
    run["ticks"] = run.get("ticks", 0) + 1
    if logon_key:
        run["logon"] = logon_key
    if live:
        run["last_live"] = now
    trim_records(state, run_id)
    state["current_run"] = run_id
    return state


def trim_records(state: dict, run_id: str) -> None:
    """記録が増えすぎないよう、新しいほうから決まった件数だけ残す。

    時刻（45日より古い等）で消さないのは、時計が未来に進んだ1回の記録で、その時刻を
    基準に記録を全部消してしまうため（3回目の評価の修正中にテストで発見）。件数で残せば、
    時計がどうずれても全部が消えることはない。いまの常駐とその記録は常に残す。
    """
    sessions = state.get("sessions", {})
    runs = state.get("runs", {})
    if len(runs) > MAX_RUNS:
        keep = set(
            sorted(runs, key=lambda k: runs[k].get("last_tick") or 0, reverse=True)[
                :MAX_RUNS
            ]
        )
        keep.add(run_id)
        for rid in [k for k in runs if k not in keep]:
            del runs[rid]
    if len(sessions) > MAX_SESSIONS:
        order = sorted(
            sessions, key=lambda k: sessions[k].get("last_seen") or 0, reverse=True
        )
        keep = set(order[:MAX_SESSIONS])
        keep |= {k for k, v in sessions.items() if v.get("run_id") == run_id}
        for sid in [k for k in sessions if k not in keep]:
            del sessions[sid]


# ---------------------------------------------------------------------------
# 復元候補の選び方
# ---------------------------------------------------------------------------

GROUP_LAST = "last"  # 前回終了時に動いていた
GROUP_ENDED = "ended"  # それ以前に閉じた


@dataclass
class Candidate:
    """復元画面の1行。"""

    record: dict
    group: str
    checked: bool


# 前回の常駐の最後の記録と、最後にセッションを見た時刻の差がこれを超えたら
# 「全部閉じてからしばらく使い、そのあと再起動した」とみなす。
# シャットダウンが「アプリが妨げています」で数分止まっても前回分を落とさないよう、
# 短すぎない値にしている。終了の知らせ（WM_QUERYENDSESSION）を受けた常駐には使わず、
# 知らせを受けられなかったとき（停電・強制終了・古い版の記録）の受け皿として残す。
END_IDLE_LIMIT_SECONDS = 15 * 60


@dataclass
class LogonInfo:
    """いまのログオンの識別。

    key: 「セッション番号:ログオン時刻（FILETIME）」。ログオンごとに変わり、
         時計の補正や画面の繋ぎ直し（RDP）では変わらない。大小ではなく一致で比べる。
    time: ログオン時刻（UNIX 時刻）。key を持たない古い記録との比較にだけ使う。
    """

    key: str | None
    time: float | None


class WTSINFOW(ctypes.Structure):
    _fields_ = [
        ("State", ctypes.c_int),
        ("SessionId", wt.DWORD),
        ("IncomingBytes", wt.DWORD),
        ("OutgoingBytes", wt.DWORD),
        ("IncomingFrames", wt.DWORD),
        ("OutgoingFrames", wt.DWORD),
        ("IncomingCompressedBytes", wt.DWORD),
        ("OutgoingCompressedBytes", wt.DWORD),
        ("WinStationName", ctypes.c_wchar * 32),
        ("Domain", ctypes.c_wchar * 17),
        ("UserName", ctypes.c_wchar * 21),
        ("ConnectTime", ctypes.c_longlong),
        ("DisconnectTime", ctypes.c_longlong),
        ("LastInputTime", ctypes.c_longlong),
        ("LogonTime", ctypes.c_longlong),
        ("CurrentTime", ctypes.c_longlong),
    ]


WTS_CURRENT_SESSION = 0xFFFFFFFF
WTS_SESSION_INFO = 24


def current_logon() -> LogonInfo:
    """いまのログオンを Windows のセッション情報（WTSSessionInfo の LogonTime）から得る。

    psutil.users() の started は「接続時刻」で、ログオン時刻ではない
    （実測: started=02:40:23.002 は ConnectTime と一致、LogonTime は 02:40:26.661）。
    取れないときだけ、代わりに psutil の接続時刻で大小比較する（key=None）。
    """
    try:
        wtsapi = ctypes.WinDLL("wtsapi32")
        buf = ctypes.c_void_p()
        n = wt.DWORD()
        ok = wtsapi.WTSQuerySessionInformationW(
            None,
            wt.DWORD(WTS_CURRENT_SESSION),
            WTS_SESSION_INFO,
            ctypes.byref(buf),
            ctypes.byref(n),
        )
        if ok and buf.value:
            try:
                info = ctypes.cast(buf, ctypes.POINTER(WTSINFOW)).contents
                if info.LogonTime:
                    return LogonInfo(
                        f"{info.SessionId}:{info.LogonTime}",
                        filetime_to_epoch(info.LogonTime),
                    )
            finally:
                wtsapi.WTSFreeMemory(buf)
    except (OSError, AttributeError, ValueError):
        pass
    log.warning("ログオンの識別値が取れません。接続時刻で代わりに見分けます")
    return LogonInfo(None, _connect_time())


def _connect_time() -> float | None:
    """いまのユーザーの接続時刻（psutil）。ログオン時刻の代わりにだけ使う。"""
    try:
        me = os.environ.get("USERNAME", "").lower()
        times = [u.started for u in psutil.users() if (u.name or "").lower() == me]
    except Exception:  # 取れなくても動作は続ける
        return None
    return max(times) if times else None


def same_logon(run: dict, logon: LogonInfo | None) -> bool:
    """その常駐が、いまと同じログオン中に動いていたか。

    分からないときは「別のログオン」とみなす（前回分を出す側に倒す。出し過ぎても
    利用者が外せるが、出さないと気づけないため）。
    """
    if logon is None:
        return False
    if logon.key and run.get("logon"):
        return run["logon"] == logon.key
    if logon.time and run.get("last_tick"):
        return run["last_tick"] >= logon.time  # key の無い古い記録だけ
    return False


# これより先の時刻の記録は、時計が未来に進んでいたときのものとして「前回」に選ばない
FUTURE_TOLERANCE_SECONDS = 86400


def previous_run(
    runs: dict,
    current_run: str | None,
    logon: LogonInfo | None = None,
    now: float | None = None,
) -> str | None:
    """「前回」にあたる常駐の ID。

    次のものを除いて、最後の記録時刻が最も新しいもの:
    * いまの常駐と、いまと同じログオン中の常駐（途中で落ちて起動し直した等）
    * セッションを一度も見ずに**すぐ終わった**常駐（再起動の直後に何も開かずに
      もう一度再起動した場合、それを前回にすると本当の前回分がすべて「以前に終了」に
      落ちるため）。セッションを見ずに長く使った常駐は飛ばさない。それを前回にして
      「前回分なし」にしないと、戻さないと決めた前回分がログオンのたびに出続ける
      （4回目の評価で見つかった）
    * 最後の記録が now より1日以上先のもの（時計が未来に進んでいたときの記録が、
      いつまでも前回であり続けないため）
    ID（起動時の時計）ではなく記録時刻で選ぶのは、起動直後に時計が巻き戻っても
    取り違えないため。
    """
    limit = (now + FUTURE_TOLERANCE_SECONDS) if now is not None else None
    others = [
        (v.get("last_tick") or 0, k)
        for k, v in runs.items()
        if k != current_run
        and not same_logon(v, logon)
        and not _brief_without_sessions(k, v)
        and (limit is None or (v.get("last_tick") or 0) <= limit)
    ]
    return max(others)[1] if others else None


def _run_started(run_id: str, run: dict) -> float | None:
    """常駐の開始時刻。first_tick が無い古い記録は、ID（起動時刻）から読む。"""
    if run.get("first_tick"):
        return run["first_tick"]
    try:
        return dt.datetime.strptime(run_id, "%Y%m%d-%H%M%S").timestamp()
    except ValueError:
        return None


def _brief_without_sessions(run_id: str, run: dict) -> bool:
    """セッションを一度も見ず、しかも短時間（END_IDLE_LIMIT 以内）で終わった常駐か。"""
    if run.get("last_live"):
        return False
    if run.get("ticks"):
        # 回数で測る（1分ごとの記録なので、15分 ≒ 15回）。時計の補正に左右されない
        return run["ticks"] <= END_IDLE_LIMIT_SECONDS // TICK_SECONDS + 1
    started, last = _run_started(run_id, run), run.get("last_tick")
    if started is None or last is None:
        return True  # 長さが分からなければ、前回分を残す側に倒す
    return last - started <= END_IDLE_LIMIT_SECONDS


def ended_with_sessions(run: dict) -> bool:
    """その常駐が「セッションが動いたまま終わった」か。

    最後まで何か動いていた（last_live が last_tick の直前）でなければ偽。
    全部閉じてから何時間も使ってから再起動した場合に、昼に閉じたものを
    チェック済みで出さないため。

    終了の知らせを受けた常駐（ending_at あり）は、その時刻の直前（SHUTDOWN_GRACE 以内）に
    動いていたかで見る。知らせを受けられなかった常駐（停電・強制終了・古い版）は、
    終わり方が分からないので END_IDLE_LIMIT の幅で見る（全部閉じてから15分以内に
    再起動すると、閉じたものも前回分に出る）。
    """
    last_tick, last_live = run.get("last_tick"), run.get("last_live")
    if not last_tick or not last_live:
        return False
    if run.get("ending_at"):
        # 知らせの時刻ではなく、最後に記録した時刻（止めている間は進まない）を基準にする。
        # スリープ明けに1回も記録しないまま再起動すると、知らせの時刻は最後の記録の
        # 何時間も後になり、動いていたものを全部落とすため（評価で見つかった）
        base = min(run["ending_at"], last_tick)
        return last_live >= base - SHUTDOWN_GRACE_SECONDS
    return last_live >= last_tick - END_IDLE_LIMIT_SECONDS


def classify(
    state: dict,
    running_ids: set[str],
    now: float,
    logon: LogonInfo | None = None,
) -> tuple[list[Candidate], str | None, float | None]:
    """記録を復元候補に振り分ける。

    戻り値: (候補, 前回の常駐の ID, 前回終了時にセッションが動いていた最後の時刻)。
    前回終了時に動いていたものと認めなかった場合、3つ目は None。
    """
    sessions = state.get("sessions", {})
    runs = state.get("runs", {})
    prev = previous_run(runs, state.get("current_run"), logon, now)
    prev_end = None
    if prev and ended_with_sessions(runs[prev]):
        prev_end = runs[prev]["last_live"]
    out = []
    for rec in sessions.values():
        if rec["session_id"] in running_ids:
            continue
        if (
            prev_end
            and rec.get("run_id") == prev
            and rec.get("last_seen", 0) >= prev_end - SHUTDOWN_GRACE_SECONDS
        ):
            out.append(Candidate(rec, GROUP_LAST, True))
        elif now - rec.get("last_seen", 0) <= HISTORY_DAYS * 86400:
            out.append(Candidate(rec, GROUP_ENDED, False))
    out.sort(key=lambda c: (c.group != GROUP_LAST, -c.record.get("last_seen", 0)))
    return out, prev, prev_end


# ---------------------------------------------------------------------------
# 復元（Windows Terminal で開く）
# ---------------------------------------------------------------------------


def find_claude_exe() -> str:
    """claude.exe の場所。見つからなければ既定の導入先を返す。"""
    default = os.path.join(os.path.expanduser("~"), ".local", "bin", "claude.exe")
    if os.path.exists(default):
        return default
    return shutil.which("claude") or default


def resume_args(
    rec: dict, info: TranscriptInfo | None, taken_names: set[str] | None = None
) -> list[str]:
    """``claude`` に渡す引数（実行ファイル名は含まない）。

    名前は利用者が付けたもの（nameSource=user）だけを渡す。taken_names（使用中・
    同じ一括で先に渡した名前）と重なるときは渡さない（同じ名前が2つ並ぶと、名前を
    宛先にした連絡が別のセッションへ届くため）。「-」で始まる名前が引数と誤読され
    ないよう、``--name=<名前>`` の形で渡す。
    """
    args = ["--resume", rec["session_id"]]
    flags = list(rec.get("flags") or [])
    has_perm = any(
        f in ("--permission-mode", "--dangerously-skip-permissions") for f in flags
    )
    if (
        not has_perm
        and info is not None
        and info.permission_mode in CARRY_PERMISSION_MODES
    ):
        flags += ["--permission-mode", info.permission_mode]
    args += flags
    name = rec.get("name") or ""
    if (
        name
        and rec.get("name_source") in ("user", "")
        and name not in (taken_names or set())
    ):
        args.append(f"--name={name}")
    return args


def _name_in(args: list[str]) -> str:
    """resume_args が付けた名前（無ければ空）。"""
    for a in args:
        if a.startswith("--name="):
            return a[len("--name=") :]
    return ""


def plan_args(
    items: list[tuple[dict, TranscriptInfo | None]], running_names: set[str]
) -> list[list[str]]:
    """一括で開くときの各件の claude の引数を、開く順に決める。

    使用中の名前と、同じ一括で先に渡した名前は付けない。launch と復元画面の表示の
    両方がこれを使う（画面の「名前なしで開く」と実際の起動を食い違わせないため。
    7回目の評価）。
    """
    taken = set(running_names)
    out = []
    for rec, info in items:
        args = resume_args(rec, info, taken)
        name = _name_in(args)
        if name:
            taken.add(name)
        out.append(args)
    return out


def tab_title(rec: dict, info: TranscriptInfo | None) -> str:
    """タブの題名。Windows Terminal の区切り文字 ; は全角に置き換える。"""
    title = (info.title if info else "") or rec.get("name") or ""
    if not title:
        title = os.path.basename(rec.get("cwd", "").rstrip("\\/")) or "claude"
    return title.replace(";", "；")


def wt_safe_args(rec: dict, args: list[str]) -> bool:
    """Windows Terminal のタブで開けるか。

    wt はコマンドラインの ; をタブの区切りとして読む。``\\;`` で逃がしても
    ``-d`` のフォルダには効かないことを実機で確かめた（そのタブは開かない）。
    ; を含むフォルダや引数は、wt を通さず別のコンソールで開く。
    """
    return ";" not in rec.get("cwd", "") and not any(";" in a for a in args)


def wt_safe(rec: dict, info: TranscriptInfo | None) -> bool:
    return wt_safe_args(rec, resume_args(rec, info))


def build_wt_command(
    wt_exe: str,
    claude_exe: str,
    items: list[tuple[dict, TranscriptInfo | None, list[str]]],
) -> list[str]:
    """選んだセッションを、復元用の名前付きの窓にタブで並べる wt.exe の引数を組み立てる。

    名前付きの窓（WT_WINDOW）にするのは、1件ずつ何回開いても同じ窓のタブとして
    まとまるようにするため（-w new だと開くたびに窓が増える）。
    items は (記録, 会話ログの情報, claude の引数)。wt_safe_args() を満たすものだけを渡すこと。
    """
    cmd = [wt_exe, "-w", WT_WINDOW]
    for i, (rec, info, args) in enumerate(items):
        if i:
            cmd.append(";")
        cmd += [
            "new-tab",
            "--title",
            tab_title(rec, info),
            "--suppressApplicationTitle",
            "-d",
            rec["cwd"],
            claude_exe,
        ]
        cmd += args
    return cmd


# 開いた直後の claude は、sessions/*.json を書くまで「実行中」に見えない。
# その間に同じセッションをもう一度開かないよう、開いてからこの秒数は実行中とみなす。
RECENT_LAUNCH_SECONDS = 120
# 復元で開く Windows Terminal の窓の名前
WT_WINDOW = "claude-restore"


def _is_recent(ts: float, now: float) -> bool:
    # 時計が後ろへ補正されると now - ts が負になる。そのときは「直前」とみなさない
    # （そうしないと、時計が追いつくまで何時間も開き直せなくなる）
    return 0 <= now - ts < RECENT_LAUNCH_SECONDS


def _launched_entries(now: float, for_write: bool = False) -> dict[str, dict]:
    """直前に開いた記録（ID → {"t": 時刻, "name": 渡した名前}）。古い形（ID → 時刻）も読む。

    for_write: 書き戻すために読むとき True。読み取りの判定（_is_recent）は「now より後」の
    記録を直前とみなさないが、書き戻しでそれを捨てると、起動の途中に別の画面や CLI が
    書いた記録を消してしまう（9回目の評価）。書き戻しでは前後どちらにも期限内なら残す。
    """
    data = load_json(LAUNCHED_PATH, {})
    out = {}
    for sid, v in (data.items() if isinstance(data, dict) else []):
        entry = v if isinstance(v, dict) else {"t": v, "name": ""}
        try:
            t = float(entry.get("t"))
        except (TypeError, ValueError):
            continue
        keep = abs(now - t) < RECENT_LAUNCH_SECONDS if for_write else _is_recent(t, now)
        if keep:
            out[sid] = entry
    return out


def recently_launched(now: float) -> set[str]:
    """直前（2分以内）に開いたセッション ID。"""
    return set(_launched_entries(now))


def recently_launched_names(now: float) -> set[str]:
    """直前に開いたセッションに渡した名前。

    開いた直後の claude は、自分の記録（sessions/*.json）を書くまで名前が「使用中」に
    見えない。その間に同じ名前をもう一度渡さないため（8回目の評価）。
    """
    return {e.get("name") for e in _launched_entries(now).values() if e.get("name")}


def remember_launched(
    ids: list[str], now: float, names: dict[str, str] | None = None
) -> None:
    data = _launched_entries(time.time(), for_write=True)
    for sid in ids:
        data[sid] = {"t": now, "name": (names or {}).get(sid, "")}
    try:
        save_json(LAUNCHED_PATH, data)
    except OSError:
        log.exception("開いた記録を保存できませんでした")


def forget_launched(ids: list[str]) -> None:
    """開けなかったものを「直前に開いた」から外す（開き直せるように）。"""
    data = _launched_entries(time.time(), for_write=True)
    for sid in ids:
        data.pop(sid, None)
    try:
        save_json(LAUNCHED_PATH, data)
    except OSError:
        log.exception("開いた記録を保存できませんでした")


@dataclass
class LaunchResult:
    """復元の結果。"""

    message: str
    launched: list[str]  # 開いたセッション ID
    skipped: list[str]  # すでに動いていたので開かなかった ID
    hidden: int = 0  # 画面を出さずに起こした件数（画面に何も現れないもの）
    # 時間切れなどで、起きたかどうか確かめられなかった ID（遅れて起きている可能性がある）
    pending: list[str] = field(default_factory=list)
    # 開けなかったものの理由（成功の文と分けて、失敗だけを目立たせるため）
    errors: list[str] = field(default_factory=list)
    # 開けなかったセッション ID → 理由（画面で、どの行が失敗したかを示すため）
    failures: dict[str, str] = field(default_factory=dict)
    # 起こした（または起こそうとした）セッション ID → 実際に渡した名前（無ければ ""）。
    # 画面が「この画面で名前を付けて開いた」を、予測ではなく実際から決めるため
    # （22回目の評価）
    names: dict[str, str] = field(default_factory=dict)
    # 連携アプリに頼むはずが、従来の開き方に戻した件数（その分は /clear を送れない。
    # 画面はこれがあれば自動で閉じずに知らせを残す）
    web_fallback: int = 0
    # 連携アプリ経由で起こした（または頼んで確認中の）ID。画面が、開いた行の表示を
    # 開いたときの開き方で固定するため（開いたあと名前が使用中に数えられて、表示が
    # 従来の開き方に変わってしまうため）
    web_ids: list[str] = field(default_factory=list)


def name_running(rec: dict, running_names: set[str]) -> bool:
    """利用者が付けた名前と同じ名前のセッションが、いま動いているか。

    再起動のあとに同じ名前のものが動いているのは、多くの場合、同じ役割のセッションが
    すでに起こし直されたということ（定期実行など）。同じ作業を二重に動かさないよう、
    こういうものは最初はチェックしない。画面・ログオン時の自動表示・CLI で同じ判定を使う
    （8回目の評価）。
    """
    would = _name_in(resume_args(rec, None))
    return bool(would) and would in running_names


def uncheck_name_running(
    cands: list["Candidate"], running_names: set[str]
) -> list["Candidate"]:
    """同じ名前のセッションが動いている候補のチェックを外す（name_running を参照）。"""
    for c in cands:
        if c.checked and name_running(c.record, running_names):
            c.checked = False
    return cands


def clean_env() -> dict:
    """CLAUDE で始まる環境変数を除いた環境。

    復元を Claude Code のセッションの中から走らせたとき（`resumer.py restore` 等）に
    これを引き継ぐと、起こした claude が「子セッション」扱いになり、会話が記録されず
    claude.ai にも出なくなる（実測）。
    """
    return {k: v for k, v in os.environ.items() if not k.upper().startswith("CLAUDE")}


def launch_env(cwd, conf):
    """claude を起こすときの env。clean_env() に、cwd が別口座の作業場なら別口座の3つを足す（trial_roles）。
    cwd と conf は必須（渡し忘れを TypeError で気づけるように・既定値を置かない）。"""
    env = clean_env()
    return trial_roles.apply(env, cwd, conf) if trial_roles else env


def is_background(rec: dict) -> bool:
    """Windows のセッション0（画面のないバックグラウンド）で動いていた記録か。"""
    return rec.get("win_session") == 0


# 起こし方（記録ごとに1つ）
HOW_TERMINAL = "terminal"  # セッション1の Windows Terminal のタブ（人が使っていたもの）
HOW_HIDDEN1 = "hidden1"  # セッション1の隠したコンソール（連携アプリが起こしていたもの）
HOW_HIDDEN0 = "hidden0"  # セッション0の隠したコンソール（バックグラウンド）


def companion_managed(rec: dict) -> bool:
    """連携アプリが起こして管理していた記録として扱うか。

    記録の managed が真で、かつ連携アプリがいま設定で有効なときだけ真。連携が無効なら、
    過去の記録に managed が残っていても通常の画面（1）のものと同じに扱う（タブで開き、
    台帳へは戻さない）。
    """
    return bool(rec.get("managed")) and companion_enabled()


def launch_how(rec: dict) -> str:
    """その記録を、元と同じ形で起こすにはどうするか。

    * セッション0で動いていた → セッション0の隠したコンソール
      （ただしデスクトップから起こすときは、launch がセッション1の隠したコンソールに回す）
    * セッション1で、連携アプリが起こして管理していた（連携が有効なときだけ・
      companion_managed）→ セッション1の隠したコンソール
      （Windows Terminal で開くと親プロセスが残り、連携アプリの台帳へ戻せないため）
    * それ以外（人がターミナルで使っていた・記録が無い）→ Windows Terminal のタブ
    """
    if is_background(rec):
        return HOW_HIDDEN0
    if companion_managed(rec):
        return HOW_HIDDEN1
    return HOW_TERMINAL


def launch(
    items: list[tuple[dict, TranscriptInfo | None]],
    running_ids: set[str] | None = None,
    running_names: set[str] | None = None,
) -> LaunchResult:
    """セッションを、元と同じ Windows セッション・同じ形で開く（launch_how）。

    隠したコンソールで起こしたもののうち連携アプリが管理していたものは、
    起動後に連携アプリの台帳へ取り込み直す（そうしないと連携アプリからの指示が「管理外」で断られる）。

    開く直前に実行中のものを取り直して外す（画面を開いたまま別の場所で開いた、
    少し前に開いたばかり、などで同じセッションを二重に開かないため）。
    名前が使用中・同じ一括の中で重なるものは、名前を付けずに開く（同じ名前が2つ並ぶと、
    名前を宛先にした連絡が別のセッションへ届くため）。
    """
    now = time.time()
    # 別口座の作業場の設定はこの起動の先頭で1度だけ読み、以下すべてに同じものを渡す
    conf = load_trial_conf()
    if running_ids is None or running_names is None:
        live = current_live(conf)
        if running_ids is None:
            running_ids = {s.session_id for s in live}
        if running_names is None:
            running_names = {s.name for s in live if s.name}
    busy = running_ids | recently_launched(now)
    todo = [it for it in items if it[0]["session_id"] not in busy]
    skipped = [it[0]["session_id"] for it in items if it not in todo]
    # 名前の重なりを見て、名前を付けるかを1件ずつ決める（画面の表示と同じ判定）。
    # 直前に開いた名前も使用中とみなす（開いた直後はまだ記録に名前が載らないため）
    taken = set(running_names) | recently_launched_names(now)
    prepared = [
        (rec, info, args) for (rec, info), args in zip(todo, plan_args(todo, taken))
    ]
    # 起こす前に「直前に開いた」として記録しておく（起動の途中で画面を閉じて開き直した
    # 場合などに、二重に起こさないため）。開けなかったものは最後に外す
    remember_launched(
        [rec["session_id"] for rec, _, _ in prepared],
        now,
        {rec["session_id"]: _name_in(a) for rec, _, a in prepared},
    )

    launched: list[str] = []
    msgs: list[str] = []
    errors: list[str] = []
    pending: list[str] = []
    failures: dict[str, str] = {}
    adopt_pids: list[int] = []
    # 連携アプリ経由で起こしたものの pid（復元後の知らせを送る宛先）
    web_pids: list[int] = []
    n_hid = 0
    n_web = 0
    n_back = 0
    web_ids: list[str] = []
    try:
        claude_exe = find_claude_exe()
        wt_exe = shutil.which("wt.exe")
        here = process_win_sessions().get(os.getpid())
        rest = prepared
        routed = [p for p in prepared if web_route_key(p[0], p[2])]
        if routed:
            web_ok, web_pending, web_skip, web_back, web_msg, web_pids = (
                launch_via_companion(routed)
            )
            launched += web_ok
            pending += web_pending
            web_ids = web_ok + web_pending
            skipped += web_skip
            n_web = len(web_ok)
            if web_msg:
                msgs.append(web_msg)
            if web_pending:
                msgs.append(
                    f"{len(web_pending)} 件は連携アプリに頼みましたが、起動を"
                    "確かめられませんでした。起動していることがあるので、2分ほど待って"
                    "から「再読み込み」で確かめてください。"
                )
            done_web = set(web_ok) | set(web_pending) | set(web_skip)
            rest = [p for p in prepared if p[0]["session_id"] not in done_web]
            if web_back:
                # 待っている間に別の場所で開かれたものは開かない（戻す直前に取り直す）
                now_running = {s.session_id for s in current_live(conf)}
                again = [
                    p[0]["session_id"]
                    for p in rest
                    if p[0]["session_id"] in now_running
                ]
                skipped += again
                rest = [p for p in rest if p[0]["session_id"] not in now_running]
                back = [p for p in rest if p[0]["session_id"] in web_back]
                n_back = len(back)
                if back:
                    reasons = sorted({web_back[p[0]["session_id"]] for p in back})
                    msgs.append(
                        f"{len(back)} 件（"
                        + "、".join(tab_title(rec, info) for rec, info, _ in back[:5])
                        + (" ほか" if len(back) > 5 else "")
                        + f"）は、{'・'.join(reasons)}ため、Windows Terminal のタブまたは"
                        "窓なし（1）で開きます（これらは連携アプリから /clear を"
                        "送れません）。"
                    )
        terminal = [p for p in rest if launch_how(p[0]) == HOW_TERMINAL]
        # 別口座の作業場は env を渡せる terminal の道でしか起こさない（hidden のタスクでは既定の口座で起きてしまう）
        refused_trial = [
            p
            for p in rest
            if launch_how(p[0]) != HOW_TERMINAL
            and trial_roles
            and trial_roles.is_trial(p[0]["cwd"], conf)
        ]
        rest = [p for p in rest if p not in refused_trial]
        for rec, info, _ in refused_trial:
            log.error(
                "別口座の作業場 %s は、画面を出さずに起こす道（裏（0）で動いていた・連携アプリの"
                "管理だった記録）では env を渡せないので起こしません。別口座で続けるなら画面から"
                "その作業場で claude を起こし、既定の口座へ戻すなら拡張 trial_roles の設定から外してください",
                trial_roles.role_of(rec["cwd"]),
            )
            errors.append(
                f"{tab_title(rec, info)} は別口座の作業場なので、画面を出さずには起こせません"
                "（拡張 trial_roles の設定から外してください）"
            )
            failures[rec["session_id"]] = "別口座の作業場は画面を出さずには起こせません"
        hidden = {
            "0": [p for p in rest if launch_how(p[0]) == HOW_HIDDEN0],
            "1": [p for p in rest if launch_how(p[0]) == HOW_HIDDEN1],
        }
        if here != 0:
            # 裏（0）で動いていたものも、デスクトップからは窓なし（1）で起こす。普通の権限
            # では S4U（セッション0）のタスクを登録できない（2026-10-10 の再起動で12件とも
            # 「アクセスが拒否されました」。使い捨てタスクで実測）。ログオフしない使い方なので
            # 違いは無い（ユーザー判断。管理者の作業や常駐を増やしてセッション0へ戻す案は採らない）
            hidden["1"] = hidden["0"] + hidden["1"]
            hidden["0"] = []

        # --- 人が使っていたもの: Windows Terminal のタブ（デスクトップからのみ） ---
        if terminal and here == 0:
            # セッション0から開くと、見えないところにターミナルが出来てしまう
            for rec, info, _ in terminal:
                errors.append(
                    f"{tab_title(rec, info)} は画面（デスクトップ）から開いてください"
                    "（いまはバックグラウンドから復元しているため開けません）"
                )
                failures[rec["session_id"]] = "画面（デスクトップ）から開いてください"
            terminal = []
        # 別口座の作業場はタブにしない（Windows Terminal の1窓は全タブ共通の env で、`wt -w` は
        # 既存の wt 本体の env を継ぐことがあるため）。consoles へ落として1件ずつ env を分ける
        tabs = [
            p
            for p in terminal
            if wt_exe
            and wt_safe_args(p[0], p[2])
            and not (trial_roles and trial_roles.is_trial(p[0]["cwd"], conf))
        ]
        consoles = [p for p in terminal if p not in tabs]
        if tabs:
            cmd = build_wt_command(wt_exe, claude_exe, tabs)
            log.info("復元: %s", subprocess.list2cmdline(cmd))
            try:
                # タブは別口座の作業場を外してある（上）ので、全タブ既定の env。cwd に None を
                # 渡すと、resumer 自身が別口座の HOME を継いでいたときに既定の置き場へ戻す（trial_roles.apply）
                subprocess.Popen(cmd, close_fds=True, env=launch_env(None, conf))
                launched += [rec["session_id"] for rec, _, _ in tabs]
                msgs.append(f"{len(tabs)} 件を Windows Terminal で開きました。")
            except OSError as e:
                log.exception("Windows Terminal を起動できませんでした")
                errors.append(
                    "Windows Terminal を起動できませんでした（"
                    + "、".join(tab_title(rec, info) for rec, info, _ in tabs)
                    + f"。{e}）"
                )
                for rec, _, _ in tabs:
                    failures[rec["session_id"]] = (
                        f"Windows Terminal を起動できませんでした（{e}）"
                    )
        # Windows Terminal が無い・; を含むものは、セッションごとに別のコンソールで開く
        n_console = 0
        for rec, info, args in consoles:
            cmd = [claude_exe] + args
            log.info("復元（コンソール）: %s", subprocess.list2cmdline(cmd))
            try:
                subprocess.Popen(
                    cmd,
                    cwd=rec["cwd"],
                    env=launch_env(rec["cwd"], conf),
                    creationflags=subprocess.CREATE_NEW_CONSOLE,
                )
                launched.append(rec["session_id"])
                n_console += 1
            except OSError as e:
                log.exception("コンソールで開けませんでした")
                errors.append(f"{tab_title(rec, info)} を開けませんでした（{e}）")
                failures[rec["session_id"]] = f"開けませんでした（{e}）"
        if n_console:
            msgs.append(f"{n_console} 件を別々のウィンドウで開きました。")

        # --- 画面を出さずに起こすもの（セッション0・連携アプリの管理だったセッション1） ---
        n_hidden = {"0": 0, "1": 0}
        for target, group in hidden.items():
            if not group:
                continue
            ids = [rec["session_id"] for rec, _, _ in group]
            try:
                results = spawn_hidden(
                    [
                        {"argv": [claude_exe] + a, "cwd": rec["cwd"]}
                        for rec, _, a in group
                    ],
                    target,
                    here,
                )
            except LaunchError as e:
                log.error("セッション%sで起こせませんでした: %s", target, e)
                if e.maybe_started:
                    # 時間切れ: 遅れて起きているかもしれない。二重に起こさないよう、
                    # 「直前に開いた」扱いのまま、失敗ではなく「確認中」として返す
                    pending += ids
                    msgs.append(
                        f"{len(ids)} 件は起動を確認できませんでした（{e}）。"
                        "起動していることがあるので、2分ほど待ってから"
                        "復元画面の「再読み込み」（または resumer.py list）で確かめてください。"
                        + (
                            "連携アプリの管理だったものは、起動を確かめられない"
                            "ため台帳へ戻していません（遅れて起きた場合は、連携アプリ"
                            "の画面から取り込んでください）。"
                            if any(companion_managed(rec) for rec, _, _ in group)
                            else ""
                        )
                    )
                else:
                    errors.append(
                        "画面を出さずに起こせませんでした（"
                        + "、".join(tab_title(rec, info) for rec, info, _ in group)
                        + f"。{e}）"
                    )
                    for rid in ids:
                        failures[rid] = f"画面を出さずに起こせませんでした（{e}）"
                continue
            for (rec, info, _), res in zip(group, results):
                if "pid" in res:
                    launched.append(rec["session_id"])
                    n_hidden[target] += 1
                    if companion_managed(rec):
                        adopt_pids.append(res["pid"])
                else:
                    errors.append(
                        f"{tab_title(rec, info)} を開けませんでした（{res.get('error')}）"
                    )
                    failures[rec["session_id"]] = (
                        f"開けませんでした（{res.get('error')}）"
                    )
        n_hid = n_hidden["0"] + n_hidden["1"]
        if n_hid:
            # 画面に何も現れないものの案内は、いちばん大事なので先頭に置く
            parts = []
            if n_hidden["0"]:
                parts.append(f"{n_hidden['0']} 件は裏（0）")
            if n_hidden["1"]:
                parts.append(f"{n_hidden['1']} 件は窓なし（1）")
            msgs.insert(
                0,
                "、".join(parts) + "で、画面を出さずに再開しました。"
                "claude.ai のセッション一覧から操作できます。",
            )
        if skipped:
            msgs.append(f"{len(skipped)} 件はすでに動いているので開きませんでした。")
    finally:
        # 起こした管理のものは台帳へ戻す。途中で想定外の例外が出ても戻す（10回目の評価）
        if adopt_pids:
            try:
                start_adopter(adopt_pids)
            except Exception:  # 取り込みの失敗で元の例外や結果を隠さない
                log.exception("台帳への取り込みを始められませんでした")
        # 復元後の知らせ（設定 companion.after_restore_message）を、連携アプリの台帳に載る
        # もの（連携アプリ経由・台帳へ取り込み直すもの）へ送る係を起こす
        if web_pids or adopt_pids:
            try:
                start_notifier(web_pids + adopt_pids)
            except Exception:  # 知らせの失敗で元の例外や結果を隠さない
                log.exception("復元後の知らせを始められませんでした")
        # 開けなかったもの（開いた・確認中のどちらでもないもの）は「直前に開いた」から
        # 外す。想定外の例外で抜けるときも外す（起こしていないものが2分間開けなく
        # なるため。9回目の評価）
        done = set(launched) | set(pending)
        # すでに動いていたもの（連携アプリが「いま動いています」と答えた・戻す直前に取り直したら
        # 動いていた）は、開けなかったものに数えない。「直前に開いた」の記録も
        # 外さずに残す（本当に動いているので、2分間は二重に開かない向きに働く。意図どおり）
        failed = [
            rec["session_id"]
            for rec, _, _ in prepared
            if rec["session_id"] not in done and rec["session_id"] not in skipped
        ]
        if failed:
            forget_launched(failed)
        # 開いた・確認中のものは、終わった時刻で記録し直す。起動に時間がかかると、
        # 始めた時刻から数えた2分が戻る前に切れてしまうため（9回目の評価）
        if done:
            remember_launched(
                [
                    rec["session_id"]
                    for rec, _, _ in prepared
                    if rec["session_id"] in done
                ],
                time.time(),
                {rec["session_id"]: _name_in(a) for rec, _, a in prepared},
            )
    msgs += errors
    for sid in failed:
        failures.setdefault(sid, "開けませんでした（詳しくはログ）")
    # 結果の件数を1行で残す（放置の自動復元を、あとからログだけで確かめられるように。10/14）
    # 頼んだ＝開いた＋確認中＋すでに動いていた＋開けなかった（「戻した」は内数）
    log.info(
        "復元の結果: 頼んだ %d 件 → 開いた %d 件（うち連携アプリ経由 %d 件）・"
        "確認中 %d 件・すでに動いていた %d 件・開けなかった %d 件"
        "（連携アプリから従来の開き方へ戻したもの %d 件は、開いた・開けなかったの内数）",
        len(items),
        len(launched),
        len(set(launched) & set(web_ids)),
        len(pending),
        len(skipped),
        len(failures),
        n_back,
    )
    return LaunchResult(
        "\n".join(msgs) or "開くものがありませんでした。",
        launched,
        skipped,
        # 画面に何も現れないもの（連携アプリ経由も含む）。画面は閉じずに案内を残す
        hidden=n_hid + n_web,
        web_fallback=n_back,
        web_ids=web_ids,
        pending=pending,
        errors=errors,
        failures=failures,
        names={rec["session_id"]: _name_in(a) for rec, _, a in prepared},
    )


# ---------------------------------------------------------------------------
# 画面を出さずに起こす（セッション0・1）
# ---------------------------------------------------------------------------


class LaunchError(Exception):
    """画面を出さずに起こすのに失敗した。

    maybe_started: 時間切れなど、実は遅れて起きているかもしれない失敗か。
    """

    def __init__(self, message: str, maybe_started: bool = False):
        super().__init__(message)
        self.maybe_started = maybe_started


TASK_LAUNCHER = os.path.join(HERE, "task_launcher.py")
TASK_LAUNCH_TIMEOUT_SEC = 60


def _current_user_name() -> str:
    """「コンピューター名\\ユーザー名」の形の実行ユーザー名（S4U タスクの指定に使う）。"""
    size = wt.ULONG(256)
    buf = ctypes.create_unicode_buffer(size.value)
    try:
        if ctypes.windll.secur32.GetUserNameExW(2, buf, ctypes.byref(size)):
            return buf.value
    except (OSError, AttributeError):
        pass
    return f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '')}"


def _xml_escape(s: str) -> str:
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def build_task_xml(target: str, user: str, command: str, arguments: str) -> str:
    """1回だけ走る使い捨てタスクの定義（タスクスケジューラの XML）。

    target "0": S4U。画面を持たないセッション0で動く（パスワード不要）。
    target "1": 対話トークン。ログオン中の利用者のデスクトップ側で動く。
    """
    if target == "1":
        principal = "<LogonType>InteractiveToken</LogonType>"
    else:
        principal = f"<UserId>{_xml_escape(user)}</UserId><LogonType>S4U</LogonType>"
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>claude-session-resumer がセッションを復元するための使い捨てタスク（起動後に自動削除）</Description></RegistrationInfo>
  <Principals><Principal id="Author">{principal}<RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>Parallel</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT5M</ExecutionTimeLimit>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec><Command>{_xml_escape(command)}</Command><Arguments>{_xml_escape(arguments)}</Arguments></Exec>
  </Actions>
</Task>
"""


def build_s4u_task_xml(user: str, command: str, arguments: str) -> str:
    """セッション0（S4U）用。build_task_xml("0", ...) と同じ。"""
    return build_task_xml("0", user, command, arguments)


def _schtasks(args: list[str]) -> None:
    try:
        res = subprocess.run(
            ["schtasks"] + args,
            capture_output=True,
            timeout=30,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise LaunchError(f"タスクスケジューラを呼び出せません: {e}") from e
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).decode("cp932", "replace").strip()
        raise LaunchError(f"タスクスケジューラの操作に失敗しました: {detail}")


def spawn_hidden(items: list[dict], target: str, here: int | None) -> list[dict]:
    """claude を、指定の Windows セッションに画面を出さずにまとめて起こす。

    起動役（task_launcher.py）が隠したコンソールで起こし、起動報告を書いてすぐ終わる。
    そのため起こした claude はどのプロセスツリーにも属さない（起動元の巻き添えで落ちず、
    連携アプリの台帳へも取り込める＝親プロセスが生きていない）。

    * いまと同じセッションへ起こすとき → 起動役を直接走らせる
    * 別のセッションへ起こすとき → 使い捨てのタスク（0=S4U、1=対話トークン）経由
      （デスクトップからセッション0へ、またはその逆へは、直接プロセスを作れないため）

    Args:
        items: ``[{"argv": [...], "cwd": "..."}, ...]``
        target: 起こす先のセッション（"0" または "1"）
        here: いまのプロセスのセッション番号
    Returns:
        items と同じ順の ``{"pid": n}`` または ``{"error": "..."}``
    """
    work = os.path.join(DATA_DIR, "launch")
    token = uuid.uuid4().hex[:12]
    # 根（\）を散らかさないよう、常駐のタスクと同じフォルダに置く（終われば消す）
    task = rf"\session-resumer\launch-{token}"
    req = os.path.join(work, f"{token}.request.json")
    resp = os.path.join(work, f"{token}.response.json")
    xml = os.path.join(work, f"{token}.task.xml")
    same = here is not None and str(here) == target
    registered = False
    try:
        os.makedirs(work, exist_ok=True)
        with open(req, "w", encoding="utf-8") as f:
            json.dump({"items": items, "response": resp}, f, ensure_ascii=False)
        if same:
            log.info("セッション%sで %d 件を起こします（直接）", target, len(items))
            done = subprocess.run(
                [pythonw_exe(), TASK_LAUNCHER, req],
                timeout=TASK_LAUNCH_TIMEOUT_SEC,
                creationflags=CREATE_NO_WINDOW,
            )
            if done.returncode != 0 and not os.path.exists(resp):
                # 起動役が報告を書けずに終わった。待っても報告は来ない。
                # 終了コード 3 は「起こしたあとで報告を書けなかった」（task_launcher.py）
                # なので、起きている可能性がある（二重に起こさないよう確認中として扱う）
                raise LaunchError(
                    f"起動役が異常終了しました（終了コード {done.returncode}）",
                    maybe_started=done.returncode == 3,
                )
        else:
            with open(xml, "w", encoding="utf-16") as f:
                f.write(
                    build_task_xml(
                        target,
                        _current_user_name(),
                        pythonw_exe(),
                        f'"{TASK_LAUNCHER}" "{req}"',
                    )
                )
            log.info("セッション%sで %d 件を起こします（%s）", target, len(items), task)
            _schtasks(["/create", "/tn", task, "/xml", xml, "/f"])
            registered = True
            _schtasks(["/run", "/tn", task])
        deadline = time.time() + TASK_LAUNCH_TIMEOUT_SEC
        while not os.path.exists(resp):
            if time.time() > deadline:
                hint = (
                    "（デスクトップにログオンしていない可能性があります）"
                    if target == "1"
                    else ""
                )
                raise LaunchError(
                    f"{TASK_LAUNCH_TIMEOUT_SEC} 秒以内に起動の報告がありませんでした{hint}。"
                    "遅れて起動している可能性があります",
                    maybe_started=True,
                )
            time.sleep(0.3)
        with open(resp, encoding="utf-8") as f:
            data = json.load(f)
    except subprocess.TimeoutExpired as e:
        raise LaunchError(
            f"起動役が時間内に終わりませんでした: {e}", maybe_started=True
        ) from e
    except (OSError, ValueError) as e:
        # 報告ファイルができたあとの読み取り失敗（共有違反など）は、起きている
        # 可能性があるので確認中にする（開き直すと二重になるため。10回目の評価）
        started = os.path.exists(resp)
        raise LaunchError(
            f"起動の準備・報告の読み取りに失敗しました: {e}", maybe_started=started
        ) from e
    finally:
        if registered:
            try:
                _schtasks(["/delete", "/tn", task, "/f"])
            except LaunchError as e:
                log.warning("使い捨てタスクを消せませんでした: %s", e)
        # 起動役が報告を書きかけで落ちたときの一時ファイル（.tmp）も片付ける
        for p in (req, resp, resp + ".tmp", xml):
            try:
                os.remove(p)
            except OSError:
                pass
    if not isinstance(data, dict):
        raise LaunchError("起動の報告の形が想定と違います", maybe_started=True)
    if str(data.get("win_session")) != target:
        # 別のセッションで起きてしまっている。開き直すと二重になるので確認中にする
        raise LaunchError(
            f"セッション{target}を指定しましたが、セッション{data.get('win_session')}で"
            "起動されました",
            maybe_started=True,
        )
    results = data.get("results")
    if (
        not isinstance(results, list)
        or len(results) != len(items)
        or not all(isinstance(x, dict) for x in results)
    ):
        raise LaunchError("起動の報告の形が想定と違います", maybe_started=True)
    return results


def spawn_in_session0(items: list[dict]) -> list[dict]:
    """セッション0に画面を出さずに起こす（spawn_hidden の別名）。"""
    return spawn_hidden(items, "0", process_win_sessions().get(os.getpid()))


# 連携アプリ（セッションの起動・指示の送り込みをするアプリ）。有効にする設定は
# 上の「常駐自身の設定（config.json）」を参照
ADOPT_WAIT_SEC = 120

# 連携アプリが設定で有効なら、復旧を連携アプリの POST /api/sessions（resume）経由にする。
# 起こしたものは連携アプリの台帳に載り、連携アプリから /clear を送れる。
# 応答しない・断られたときは従来の開き方に戻す（復旧そのものは止めない）。
# False にすると、設定が有効でも連携アプリ経由にしない（試験・確認用の主スイッチ）
USE_COMPANION_RESUME = True
# 連携アプリのプロジェクトの置き場の種類（連携アプリの settings.json の <種類>_dir）
COMPANION_ROOT_GROUPS = ("developing", "working")


def companion_roots() -> dict[str, str]:
    """連携アプリのプロジェクトの親フォルダを、連携アプリの設定から呼ぶたびに読む。

    解釈は連携アプリと同じ（前後の空白を除き、環境変数と ~ を展開して絶対パスにする）。
    キーが無い・空・文字列でない置き場は返さない（その置き場は従来の開き方で開く）。
    連携アプリも未設定の置き場は使わないため、こちらも既定の場所を決め打ちしない。
    連携アプリは設定を起動時に1回だけ読むので、書き換えたら連携アプリを起動し直すまで
    食い違う（その間は連携アプリが 400 で断り、従来の開き方に戻るだけ）。値は絶対パスで
    書くこと（相対パスはそれぞれのプロセスの作業フォルダを基準にしてしまう）。
    連携が無効なら空の dict（従来の開き方だけで開く）。
    """
    settings_path = companion_config()["settings"]
    if not settings_path:
        return {}
    settings = companion_settings(settings_path)
    roots = {}
    for group in COMPANION_ROOT_GROUPS:
        value = settings.get(group + "_dir")
        if isinstance(value, str) and value.strip():
            roots[group] = _expand_path(value.strip())
        elif group not in _missing_root_logged:
            # 設定が戻された等で黙って従来の開き方になるのを、ログで気づけるようにする
            _missing_root_logged.add(group)
            log.info(
                "連携アプリの設定（%s）の %s_dir が無い・空・不正なため（設定が読めないときも）、この置き場のセッションは"
                "従来の開き方で開きます",
                settings_path,
                group,
            )
    return roots


# 置き場が欠けていると知らせたもの（プロセスごとに1回だけログに出す）
_missing_root_logged: set[str] = set()


# ログオン直後は連携アプリがまだ応答しないことがある。この秒数までは待って試し直す
COMPANION_WAIT_SEC = 120
COMPANION_POLL_SEC = 5
# 1件の起動の応答を待つ秒数（連携アプリは claude の登録まで最大45秒待ってから返す）
COMPANION_POST_TIMEOUT = 150
COMPANION_PARALLEL = 4


def companion_project_key(cwd: str) -> str | None:
    """作業フォルダから連携アプリのプロジェクトキー（developing/<フォルダ>…）を作る。

    連携アプリのプロジェクトの下に無いフォルダ・連携が無効なときは None（従来の開き方で開く）。
    """
    if not cwd:
        return None
    path = os.path.normpath(cwd)
    for group, root in companion_roots().items():
        # ドライブ直下（D:\）でも区切りが重ならないよう、末尾の区切りを外して比べる
        base = os.path.normpath(root).rstrip(os.sep)
        if os.path.normcase(path).startswith(os.path.normcase(base) + os.sep):
            parts = path[len(base) + 1 :].split(os.sep)
            if any(p in ("", ".", "..") for p in parts):
                return None
            return group + "/" + "/".join(parts)
    return None


def web_route_key(rec: dict, args: list[str] | None = None) -> str | None:
    """連携アプリ経由で再開するならそのプロジェクトキー、従来の開き方なら None。

    名前が重なって「名前を付けずに開く」予定のもの（args に名前が無い）は従来の開き方に回す。
    連携アプリの resume は会話の題名のまま起こし、名前を外せないため（外さないと同じ名前が
    2つ並び、見分けがつかなくなる）。
    """
    if not USE_COMPANION_RESUME:
        return None
    key = companion_project_key(rec.get("cwd", ""))
    if not key:
        return None
    if args is not None and _name_in(resume_args(rec, None)) and not _name_in(args):
        return None
    return key


# 連携アプリの選択肢にある権限モード。これ以外を
# 送ると 400 で断られて従来の開き方に戻るので、送らずに連携アプリの既定に任せる
COMPANION_PERMISSION_MODES = {
    "auto",
    "acceptEdits",
    "plan",
    "manual",
    "dontAsk",
    "bypassPermissions",
}

# 連携アプリが「起こす前の検証」で断ったと分かる文（従来の開き方に戻してよいもの）。
# 連携アプリは起こしたあとに出たエラー（時間切れ・別のセッションで起きた等）も 400 で返すので、
# ここに無い 400・500 は起きているかもしれないとみなし、戻さずに確認中にする（二重に
# 起こさないため）
COMPANION_SAFE_REFUSALS = (
    "指定が不正",
    "記録が見つかりません",
    "別のフォルダ",
    "作業ディレクトリが見つかりません",
    "通常権限で起動できません",
    "実行ファイルが見つかりません",
    "設定ファイルを読めませんでした",
    "設定ファイルを更新できませんでした",
    "JSON のオブジェクト",
    "文字列で指定",
    # 連携アプリが返す断りの文に含まれる語（拡張 trial_roles の作業場を env を渡せない道で
    # 起こすことになった・別口座が未ログイン）。連携アプリの文と照らすので語は変えない。
    # どちらも連携アプリは再開の確かめ・信頼登録・起動より前に断る
    "試用の役",
    "試用の口座の設定",
)
# ログオンからこの秒数のうちは、連携アプリが起きるのを長く待つ（それ以外は短く見切る）
COMPANION_LOGON_WINDOW = 15 * 60
COMPANION_QUICK_WAIT_SEC = 5


def companion_wait_sec() -> float:
    """連携アプリの応答を待つ長さ。ログオン直後だけ長く待ち、手で開くときは短く見切る。

    連携アプリを止めているときに、1件開くたびに2分待たされないため。
    """
    logon = current_logon()
    if (
        logon is not None
        and logon.time
        and time.time() - logon.time < COMPANION_LOGON_WINDOW
    ):
        return COMPANION_WAIT_SEC
    return COMPANION_QUICK_WAIT_SEC


def companion_body(
    rec: dict, info: "TranscriptInfo | None", quiet: bool = False
) -> dict:
    """POST /api/sessions に送るボディ（resume・権限モード・起動先・権限）。"""
    flags = list(rec.get("flags") or [])
    body = {
        "project": companion_project_key(rec.get("cwd", "")),
        "resume": rec["session_id"],
        # 元のセッションに戻す（記録が無い古いものはデスクトップ側）
        "win_session": "0" if rec.get("win_session") == 0 else "1",
    }
    mode = ""
    if "--dangerously-skip-permissions" in flags:
        mode = "bypassPermissions"
    elif "--permission-mode" in flags and flags.index("--permission-mode") + 1 < len(
        flags
    ):
        mode = flags[flags.index("--permission-mode") + 1]
    elif info is not None and info.permission_mode in CARRY_PERMISSION_MODES:
        mode = info.permission_mode
    if mode in COMPANION_PERMISSION_MODES:
        body["permission_mode"] = mode
    elif mode and not quiet:
        log.info(
            "連携アプリの選択肢に無い権限モードは送りません（既定に任せる）: %s", mode
        )
    # モデルは送らない（連携アプリの選択肢は opus / sonnet などの短い名前だけで、記録にある
    # 正式な ID を送ると 400 で断られて従来の開き方に戻るため。連携アプリの既定のモデルで起きる）
    # 再起動前の権限を引き継ぐ。読めなかったもの（セッション0は昇格して動く）は既定に任せる
    if rec.get("elevated") is True:
        body["elevation"] = "admin"
    elif rec.get("elevated") is False:
        body["elevation"] = "standard"
    return body


def _companion_call(
    method: str, path: str, body: dict | None, timeout: float
) -> tuple[int | None, dict]:
    """連携アプリを呼ぶ。(状態コード, 応答)。つながらなければ (None, {"error": …})。"""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        companion_url() + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8") or "{}")
            return resp.status, payload if isinstance(payload, dict) else {}
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode("utf-8") or "{}")
        except (ValueError, OSError):
            payload = {}
        return e.code, payload if isinstance(payload, dict) else {}
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as e:
        # 応答の途中切れ（IncompleteRead 等）も「確かめられなかった」として返す
        return None, {"error": str(e)}


def wait_companion(total: float | None = None) -> bool:
    """連携アプリが応答するまで待つ（ログオン直後はまだ起きていないことがある）。

    どんな状態コードでも返ってくれば応答あり（プロジェクト未指定の 400 で確かめる）。
    待つ長さの既定は、呼んだときの COMPANION_WAIT_SEC（定義した時点の値で固定しない）。
    """
    deadline = time.monotonic() + (COMPANION_WAIT_SEC if total is None else total)
    while True:
        status, _ = _companion_call("GET", "/api/projects/resumable", None, 5)
        if status is not None:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(COMPANION_POLL_SEC)


def launch_via_companion(
    group: list[tuple[dict, "TranscriptInfo | None", list[str]]],
) -> tuple[list[str], list[str], list[str], dict[str, str], str, list[int]]:
    """連携アプリに resume で起こしてもらう。

    戻り値: (起こしたもの, 起動を確認中のもの, すでに動いていたもの,
    従来の開き方に戻すもの（ID→理由）, 案内, 起こしたものの pid（応答に載っていた分）)。
    従来へ戻すのは、連携アプリが応答しない・起こす前の検証で断った（404・COMPANION_SAFE_REFUSALS）
    と分かるものだけ。それ以外（時間切れ・502・起こしたあとのエラーの 400/500・想定外の例外）は
    起きているかもしれないので、戻さずに「確認中」にする（二重に起こさないため）。
    """
    if not wait_companion(companion_wait_sec()):
        why = "連携アプリが応答しなかった"
        log.warning("%s（%s）。従来の開き方で開きます", why, companion_url())
        return [], [], [], {rec["session_id"]: why for rec, _, _ in group}, "", []

    def one(item):
        rec, info, _ = item
        body = companion_body(rec, info)
        try:
            status, resp = _companion_call(
                "POST", "/api/sessions", body, COMPANION_POST_TIMEOUT
            )
        except (
            Exception
        ) as e:  # 想定外でも全体を止めない。起きたかもしれないので確認中に
            log.exception("連携アプリへの依頼で想定外のエラー: %s", body["project"])
            status, resp = None, {"error": str(e)}
        return rec, body, status, resp

    launched, pending, skipped, fallback, pids = [], [], [], {}, []
    with concurrent.futures.ThreadPoolExecutor(max_workers=COMPANION_PARALLEL) as ex:
        for rec, body, status, resp in ex.map(one, group):
            sid = rec["session_id"]
            if status == 200 and resp.get("ok"):
                launched.append(sid)
                pid = _to_int((resp.get("session") or {}).get("pid"))
                if pid:
                    pids.append(pid)
                log.info(
                    "連携アプリ経由で再開しました: %s（pid=%s・%s）",
                    body["project"],
                    (resp.get("session") or {}).get("pid"),
                    resp.get("warning") or "警告なし",
                )
            elif status == 400 and "動いています" in str(resp.get("error")):
                # 連携アプリが「その会話はいま動いている」と断った。従来の開き方に戻すと
                # 二重に起こすので、すでに動いていたものとして扱う
                skipped.append(sid)
                log.info("連携アプリ: すでに動いています: %s", body["project"])
            elif status == 404 or (
                status == 400
                and any(w in str(resp.get("error")) for w in COMPANION_SAFE_REFUSALS)
            ):
                fallback[sid] = "連携アプリが断った"
                log.warning(
                    "連携アプリが起こす前に断ったので、従来の開き方に戻します: %s（%s: %s）",
                    body["project"],
                    status,
                    resp.get("error"),
                )
            else:
                pending.append(sid)
                log.warning(
                    "連携アプリ経由の再開を確かめられません: %s（%s: %s）",
                    body["project"],
                    status,
                    resp.get("error"),
                )
    msg = ""
    if launched:
        msg = (
            f"{len(launched)} 件は連携アプリ経由で、画面を出さずに再開しました"
            "（claude.ai から操作。連携アプリから /clear を送れます）。"
        )
    return launched, pending, skipped, fallback, msg, pids


def companion_url() -> str:
    """連携アプリの URL。

    設定の companion.url があればそれ（末尾の / は外す）。無ければ連携アプリの settings の
    port、それも無ければ 5002 番で 127.0.0.1 を呼ぶ。
    """
    conf = companion_config()
    if conf["url"]:
        return conf["url"].rstrip("/")
    port = companion_settings(conf["settings"]).get("port") or COMPANION_DEFAULT_PORT
    return f"http://127.0.0.1:{_to_int(port) or COMPANION_DEFAULT_PORT}"


def start_adopter(pids: list[int]) -> None:
    """起こした claude を連携アプリの台帳へ取り込み直す係を、切り離して走らせる。

    claude が自分の sessions/*.json を書くまで待ってから取り込む必要がある。復元画面は
    すぐ閉じるので、待つ係を別のプロセスにする（画面と一緒に終わらないように）。
    """
    try:
        subprocess.Popen(
            [pythonw_exe(), os.path.abspath(__file__), "adopt"]
            + [str(p) for p in pids],
            close_fds=True,
            creationflags=subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP,
        )
    except OSError:
        log.exception("台帳へ取り込む係を起動できませんでした")


def _registered(pid: int, homes: list[str]) -> bool:
    """起こした claude が、自分の記録（sessions/<pid>.json）を書き終えたか。

    homes（claude_homes）の各置き場を見る（別口座の作業場は別口座の置き場に書く）。
    強制終了の前に残った同じ pid の古い記録と取り違えないよう、記録の起動時刻と
    プロセスの起動時刻が合うことまで確かめる。
    """
    for home in homes:
        rec = load_json(os.path.join(home, "sessions", f"{pid}.json"), None)
        if isinstance(rec, dict) and _registered_record(pid, rec):
            return True
    return False


def _registered_record(pid: int, rec: dict) -> bool:
    """sessions/<pid>.json の中身が、いま動いている pid のものか。"""
    try:
        created = psutil.Process(pid).create_time()
    except psutil.Error:
        return False
    started = _to_int(rec.get("procStart"))
    if started:
        return abs(filetime_to_epoch(started) - created) < 2.0
    return True


def cmd_adopt(pids: list[int]) -> int:
    """起こした claude が登録を終えるのを待ち、連携アプリの台帳へ取り込む。

    連携アプリがまだ起動していない（ログオン直後）・一時的に断られた場合は、
    期限まで3秒ごとにやり直す。最後まで取り込めなかったものはログに残す。
    連携アプリが設定されていなければ何もしない。
    """
    if not companion_enabled():
        log.info("連携アプリが設定されていないので、台帳へは取り込みません: %s", pids)
        return 0
    url = companion_url()
    homes = claude_homes(load_trial_conf())
    pending = set(pids)
    last_error: dict[int, str] = {}
    deadline = time.time() + ADOPT_WAIT_SEC
    while pending and time.time() < deadline:
        for pid in list(pending):
            if not _registered(pid, homes):
                continue
            try:
                req = urllib.request.Request(
                    f"{url}/api/sessions/{pid}/adopt", data=b"", method="POST"
                )
                with urllib.request.urlopen(req, timeout=10) as res:
                    log.info("台帳へ取り込みました: pid=%s %s", pid, res.read()[:200])
                pending.discard(pid)
            except urllib.error.HTTPError as e:
                last_error[pid] = f"HTTP {e.code}: {e.read()[:200]!r}"
            except (urllib.error.URLError, OSError) as e:
                last_error[pid] = str(e)
        if pending:
            time.sleep(3)
    for pid in pending:
        log.warning(
            "台帳へ取り込めませんでした: pid=%s（%s）",
            pid,
            last_error.get(pid, "時間内に登録されませんでした"),
        )
    return 0


# 復元後の知らせ（再起動のあと、起こしたセッションへ人が一斉に送っていた連絡を代わりに送る）。
# 文面は設定の companion.after_restore_message。空・無いなら送らない。
# 送るのはログオンからこの秒数のうちの復元だけ（手で選んで開くのも再起動の復元のうちなので送る。
# 過ぎてから手で1件開いたときに「再起動した」と送らない）
NOTIFY_LOGON_WINDOW = 60 * 60
# 宛先が受け取れる（台帳に載り入力待ちになる）まで、この秒数までやり直す
NOTIFY_WAIT_SEC = 15 * 60
NOTIFY_POLL_SEC = 15
# 1件の送信の応答を待つ秒数（連携アプリは本文が会話記録に載るのを確かめてから返す）
NOTIFY_POST_TIMEOUT = 120
# まだ受け取れないだけでやり直してよい断り（台帳に無い＝取り込み前・作業中・書きかけ）
NOTIFY_RETRY_STATUSES = (403, 409)
# 400 のうち、打つ前に断ったと分かる文（claude が自分の記録をまだ書いていない・取り込み前）。
# 連携アプリの文と照らすので語は変えない
NOTIFY_RETRY_400 = ("稼働中のセッションが見つかりません",)
# つなぐ前の失敗（連携アプリが起きていない・起こし直し中）と分かる文。届いていないのでやり直す。
# 応答の途中で切れたもの（届いた恐れがある）は含めない
NOTIFY_RETRY_UNREACHABLE = ("10061", "refused")


def after_restore_message() -> str:
    """復元後の知らせの文面（設定 companion.after_restore_message）。無効なら空文字。

    連携アプリが無効なら送れないので空文字。前後の空白は外す。
    """
    if not companion_enabled():
        return ""
    comp = load_config().get("companion")
    value = comp.get("after_restore_message") if isinstance(comp, dict) else None
    if value is not None and not isinstance(value, str):
        # 数や配列を書いた設定の誤りは、黙って送らないと気づけないのでログに残す
        log.warning(
            "設定 companion.after_restore_message が文字ではないので、復元後の知らせは送りません（%s）",
            type(value).__name__,
        )
        return ""
    return value.strip() if isinstance(value, str) else ""


def start_notifier(pids: list[int]) -> None:
    """起こしたセッションへ復元後の知らせを送る係を、切り離して走らせる。

    文面が設定されていない・ログオンから NOTIFY_LOGON_WINDOW を過ぎた復元なら何もしない。
    宛先が受け取れるようになるまで待つので、画面と一緒に終わらないよう別のプロセスにする。
    """
    if not pids or not after_restore_message():
        return
    logon = current_logon()
    if not (
        logon is not None
        and logon.time
        and time.time() - logon.time < NOTIFY_LOGON_WINDOW
    ):
        log.info("ログオン直後の復元ではないので、復元後の知らせは送りません: %s", pids)
        return
    try:
        subprocess.Popen(
            [pythonw_exe(), os.path.abspath(__file__), "notify"]
            + [str(p) for p in pids],
            close_fds=True,
            creationflags=subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP,
        )
    except OSError:
        log.exception("復元後の知らせを送る係を起動できませんでした")


def cmd_notify(pids: list[int]) -> int:
    """復元後の知らせを、連携アプリの POST /api/sessions/<pid>/send で1件ずつ送る。

    受け取れないうち（台帳に無い 403・作業中や書きかけの 409・記録を書く前の 400
    「稼働中のセッションが見つかりません」・連携アプリにつながらない）は NOTIFY_POLL_SEC ごとに
    NOTIFY_WAIT_SEC までやり直す。届いたかもしれない失敗（送信の途中のエラーの 400・500・
    時間切れ・応答の途中で切れた）は二重に送らないようやり直さない。
    プロセスが終わった宛先は外す。結果はログに1件ずつ残す。
    """
    message = after_restore_message()
    if not message:
        log.info("復元後の知らせの文面が設定されていないので送りません: %s", pids)
        return 0
    pending = list(dict.fromkeys(pids))
    last_error: dict[int, str] = {}
    sent = 0
    deadline = time.time() + NOTIFY_WAIT_SEC
    while pending and time.time() < deadline:
        for pid in list(pending):
            if not psutil.pid_exists(pid):
                log.warning(
                    "復元後の知らせ: 宛先が終わっていたので送りません: pid=%s", pid
                )
                pending.remove(pid)
                continue
            status, resp = _companion_call(
                "POST",
                f"/api/sessions/{pid}/send",
                {"text": message, "wait_idle_sec": 0},
                NOTIFY_POST_TIMEOUT,
            )
            error = str(resp.get("error") or "")
            if status == 200 and resp.get("ok"):
                log.info("復元後の知らせを送りました: pid=%s", pid)
                pending.remove(pid)
                sent += 1
            elif (
                status in NOTIFY_RETRY_STATUSES
                or (status == 400 and any(w in error for w in NOTIFY_RETRY_400))
                or (
                    status is None
                    and any(w in error.lower() for w in NOTIFY_RETRY_UNREACHABLE)
                )
            ):
                last_error[pid] = f"{status}: {error}"
            else:
                log.warning(
                    "復元後の知らせを送れなかったか確かめられません（二重に送らないよう"
                    "やり直しません）: pid=%s（%s: %s）",
                    pid,
                    status,
                    error,
                )
                pending.remove(pid)
        if pending:
            time.sleep(NOTIFY_POLL_SEC)
    for pid in pending:
        log.warning(
            "復元後の知らせを時間内に送れませんでした: pid=%s（%s）",
            pid,
            last_error.get(pid, "不明"),
        )
    log.info("復元後の知らせの結果: 宛先 %d 件 → 送った %d 件", len(set(pids)), sent)
    return 0


# ---------------------------------------------------------------------------
# 共通: いまの状況を集める
# ---------------------------------------------------------------------------


# 起きてからこの秒数より新しい claude は、まだ sessions/*.json を書いていないことがあるので数えない
FORMAT_CHECK_MIN_AGE_SEC = 120
# 形の変化の疑いを、1つのプロセスで1度だけログへ出すための印
_format_warned = False


def unrecorded_claude_pids(
    records: list[dict],
    procs: dict[int, ClaudeProc],
    live: list[LiveSession],
    now: float | None = None,
) -> list[int]:
    """動いている claude のうち、sessions/*.json からも引数からも記録できなかったもの。

    sessions/*.json と会話ログは Claude Code の公開の仕様ではない内部のファイルなので、
    更新で形（pid・sessionId・procStart・kind）が変わると、記録が黙って空になる。その兆し
    を拾う。非対話（-p・kind が interactive でない記録）と、起きた直後のものは数えない。
    """
    now = time.time() if now is None else now
    known = {s.pid for s in live}
    known |= {
        _to_int(rec.get("pid"))
        for rec in records
        if rec.get("kind", "interactive") != "interactive"
    }
    out = []
    for pid, proc in procs.items():
        if pid in known:
            continue
        if proc.argv and parse_argv(proc.argv)["print"]:
            continue
        if proc.created is None or now - proc.created < FORMAT_CHECK_MIN_AGE_SEC:
            continue
        out.append(pid)
    return sorted(out)


def warn_if_format_changed(records, procs, live, now: float | None = None) -> bool:
    """sessions/*.json で1件も照らせず、記録できない claude があるとき、形の変化を疑う警告をログへ1度出す。

    コマンドラインの --resume から拾ったセッション（source="cmdline"）は数えない。復元を
    経たセッションはほとんど --resume 付きで動くので、それを数えると json の形が変わっても
    警告が出ず、新しく始めたセッションだけが黙って記録から落ちる（評価の中）。
    json で1件でも照らせていれば出さない（一部だけ記録できないのは、権限で引数が読めない等の
    ほかの理由がありうるため）。出したら True。
    """
    global _format_warned
    if _format_warned or any(s.source != "cmdline" for s in live):
        return False
    pids = unrecorded_claude_pids(records, procs, live, now)
    if not pids:
        return False
    _format_warned = True
    log.warning(
        "記録できない Claude Code が %d 個あります（pid: %s）。"
        "Claude Code の更新で sessions/*.json の形が変わった恐れがあります"
        "（CLAUDE_CONFIG_DIR で別の置き場を使っているときも同じになります）。"
        "このままでは再起動の後に復元できません",
        len(pids),
        ", ".join(str(p) for p in pids),
    )
    return True


def current_live(conf) -> list[LiveSession]:
    """いま動いているセッション。Windows のセッション番号と管理元も添える。

    conf（load_trial_conf の戻り）の別口座の置き場の sessions も見て、各セッションに
    見つけた置き場（source_home）を添える。再開してよいかの絞り込み（resumable_here）は
    ここではかけない（動いている別口座のセッションが見えないと、同じ作業場を二重に起こすため）。
    """
    procs = scan_claude_processes()
    records = []
    for home in claude_homes(conf):
        for data in read_session_files(os.path.join(home, "sessions")):
            data[SOURCE_HOME_KEY] = home
            records.append(data)
    # json を書かない古い版（コマンドラインから拾うもの）は既定の置き場の会話ログから cwd を引く
    live = live_sessions(records, procs, os.path.join(CLAUDE_HOME, "projects"))
    try:
        warn_if_format_changed(records, procs, live)
    except Exception:  # 見張りの失敗で毎分の記録を止めない
        log.exception("内部ファイルの形の見張りに失敗しました")
    sessions_of = process_win_sessions()
    managed = companion_managed_pids(procs)
    for s in live:
        s.win_session = sessions_of.get(s.pid)
        s.managed = s.pid in managed
        s.elevated = process_elevation(s.pid)
    return live


def daemon_alive(state: dict) -> bool:
    """状態ファイルに書かれた常駐が、いまも動いているか（PID 再利用は起動時刻で見分ける）。"""
    d = state.get("daemon") or {}
    if not d.get("pid"):
        return False
    try:
        created = psutil.Process(int(d["pid"])).create_time()
    except psutil.Error:
        return False
    return d.get("created") is None or abs(created - d["created"]) < 0.5


@dataclass
class Overview:
    """復元画面に出すものひとそろい。"""

    candidates: list[Candidate]
    prev_run: str | None
    prev_end: float | None
    running_ids: set[str]
    daemon_ok: bool  # 常駐が動いていて記録中か
    last_tick: float | None  # 常駐が最後に記録した時刻
    state_error: str = ""  # 状態ファイルが読めないときの理由
    running_names: set[str] = field(default_factory=set)  # 使用中の名前


def gather_candidates(now: float | None = None) -> Overview:
    """復元画面・一覧用に、候補と記録の状況をまとめて返す。"""
    now = now or time.time()
    state_error = ""
    try:
        state = load_state()
    except StateUnavailable as e:
        # 画面は状態ファイルに書かないので、空のまま表示して理由を出す
        state, state_error = empty_state(), str(e)
    ok = daemon_alive(state)
    last_tick = None
    if ok:
        last_tick = (state.get("runs", {}).get(state.get("current_run")) or {}).get(
            "last_tick"
        )
    else:
        # 常駐が止まっている（再起動直後でまだ起動していない等）なら、
        # 状態ファイルの最後の常駐が「前回」にあたる
        state["current_run"] = None
    conf = load_trial_conf()
    live = current_live(conf)
    running = {s.session_id for s in live} | recently_launched(now)
    running_names = {s.name for s in live if s.name}
    cands, prev, prev_end = classify(state, running, now, current_logon())
    # 別口座の作業場は別口座の置き場の会話だけ、ほかは既定の置き場の会話だけを再開の候補にする
    # （候補を集めた直後にかける。画面・list・restore はすべてここを通る）
    cands = [c for c in cands if resumable_here(c.record, conf)]
    # 直前に開いた名前も「動いている」とみなす（まだ sessions に現れていないことがある）
    uncheck_name_running(cands, running_names | recently_launched_names(now))
    return Overview(
        cands, prev, prev_end, running, ok, last_tick, state_error, running_names
    )


# ---------------------------------------------------------------------------
# 常駐
# ---------------------------------------------------------------------------


def pythonw_exe() -> str:
    """コンソールを出さない pythonw.exe。"""
    exe = sys.executable
    cand = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return cand if os.path.exists(cand) else exe


def mark_ending(state: dict, run_id: str, now: float) -> None:
    """終了の知らせを受けた時刻を、いまの常駐の記録に書く（以後の記録は止める）。

    すでに印があれば最初の時刻のまま（止めている最中の2回目の知らせで書き直さない）。
    """
    run = state.setdefault("runs", {}).get(run_id)
    if run is not None:
        run.setdefault("ending_at", now)


def clear_ending(state: dict, run_id: str) -> bool:
    """終了が取りやめられたので、終了の印を外す。外したら True。"""
    run = state.get("runs", {}).get(run_id) or {}
    return run.pop("ending_at", None) is not None


def ending_paused(state: dict, run_id: str, now: float) -> bool:
    """終了の知らせを受けて記録を止めている最中か。

    止めてから ENDING_STALE を過ぎても生きていれば、終了は取りやめられたとみなして
    印を外し、偽を返す（取りやめの知らせを取りこぼしたときの受け皿）。
    """
    ending = (state.get("runs", {}).get(run_id) or {}).get("ending_at")
    if not ending:
        return False
    if 0 <= now - ending < ENDING_STALE_SECONDS:
        return True
    log.warning(
        "終了の知らせから %d 秒経っても動いているので、記録を再開します", now - ending
    )
    clear_ending(state, run_id)
    return False


WM_QUERYENDSESSION = 0x0011
WM_ENDSESSION = 0x0016
ENDSESSION_CLOSEAPP = 0x00000001
WM_CLOSE = 0x0010
WM_DESTROY = 0x0002

_LRESULT = ctypes.c_ssize_t
_WNDPROC = ctypes.WINFUNCTYPE(_LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


class _WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wt.UINT),
        ("lpfnWndProc", _WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE),
        ("hIcon", wt.HICON),
        ("hCursor", wt.HANDLE),
        ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
    ]


def _user32():
    """終了の知らせ用の user32（argtypes をほかと共有しないよう、別に読む）。"""
    u = ctypes.WinDLL("user32", use_last_error=True)
    u.DefWindowProcW.restype = _LRESULT
    u.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    u.RegisterClassW.restype = wt.ATOM
    u.RegisterClassW.argtypes = [ctypes.POINTER(_WNDCLASSW)]
    u.CreateWindowExW.restype = wt.HWND
    u.CreateWindowExW.argtypes = [
        wt.DWORD,
        wt.LPCWSTR,
        wt.LPCWSTR,
        wt.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wt.HWND,
        wt.HMENU,
        wt.HINSTANCE,
        wt.LPVOID,
    ]
    u.GetMessageW.restype = wt.BOOL
    u.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
    u.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
    u.DispatchMessageW.restype = _LRESULT
    u.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
    u.DestroyWindow.argtypes = [wt.HWND]
    u.PostQuitMessage.argtypes = [ctypes.c_int]
    u.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    return u


class EndSessionWatcher:
    """ログオフ・シャットダウンの知らせを受ける、見えない窓（別スレッド）。

    常駐は pythonw で動き窓を持たないため、そのままでは Windows は何も知らせずに
    止める。見えない普通の窓（メッセージ専用の窓は一斉の知らせを受けない）を持ち、
    WM_QUERYENDSESSION で on_ending、取りやめ（WM_ENDSESSION の FALSE）で
    on_cancelled を呼ぶ。終了を妨げないよう、知らせには必ず TRUE を返す。
    """

    CLASS_NAME = "ClaudeSessionResumerEndSession"

    def __init__(self, on_ending, on_cancelled):
        import threading

        self._on_ending = on_ending
        self._on_cancelled = on_cancelled
        # 窓ごとにクラス名を分ける。同じ名前で2回登録すると2回目は失敗し、2つ目の窓が
        # 1つ目の処理を使ってしまう（テストで実測）
        self._class_name = f"{self.CLASS_NAME}-{uuid.uuid4().hex[:8]}"
        self.hwnd = None
        self._ready = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="end-session", daemon=True
        )

    def start(self, timeout: float = 5.0) -> bool:
        """窓を作って知らせを待ち始める。作れたら True。"""
        self._thread.start()
        self._ready.wait(timeout)
        return bool(self.hwnd)

    def stop(self) -> None:
        if self.hwnd:
            self._u.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
            self._thread.join(5)

    def _proc(self, hwnd, msg, wparam, lparam):
        try:
            if msg in (WM_QUERYENDSESSION, WM_ENDSESSION):
                # 本物の再起動でどの印（ログオフ・CLOSEAPP 等）が来るかを確かめるため
                log.info(
                    "終了の知らせ: msg=0x%04x wParam=%d lParam=0x%08x",
                    msg,
                    wparam or 0,
                    (lparam or 0) & 0xFFFFFFFF,
                )
            if msg in (WM_QUERYENDSESSION, WM_ENDSESSION) and (
                lparam & ENDSESSION_CLOSEAPP
            ):
                # 更新の導入等が「アプリを閉じて」と頼むだけで、Windows は終わらない。
                # 記録は止めない（止めると最長10分、記録が抜ける）
                log.info("アプリを閉じる依頼を受けました（Windows は終了しません）")
                return 1 if msg == WM_QUERYENDSESSION else 0
            if msg == WM_QUERYENDSESSION:
                self._on_ending()
                return 1  # 終了を妨げない
            if msg == WM_ENDSESSION:
                if wparam:
                    # 本当に終わる。問い合わせが来なかった強制の終了でも印を付ける
                    # （印が既にあれば最初の時刻のまま）
                    self._on_ending()
                else:
                    self._on_cancelled()
                return 0
            if msg == WM_CLOSE:
                self._u.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                self._u.PostQuitMessage(0)
                return 0
        except Exception:  # 知らせの処理で失敗しても、終了は妨げない
            log.exception("終了の知らせの処理に失敗しました")
            if msg == WM_QUERYENDSESSION:
                return 1
        return self._u.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _run(self) -> None:
        try:
            self._u = _user32()
            self._wndproc = _WNDPROC(
                self._proc
            )  # 参照を持ち続ける（GC で消えると落ちる）
            hinst = _kernel32.GetModuleHandleW(None)
            wc = _WNDCLASSW()
            wc.lpfnWndProc = self._wndproc
            wc.hInstance = hinst
            wc.lpszClassName = self._class_name
            if not self._u.RegisterClassW(ctypes.byref(wc)):
                log.error(
                    "終了の知らせを受ける窓の種類を登録できません（%d）",
                    ctypes.get_last_error(),
                )
                return
            self.hwnd = self._u.CreateWindowExW(
                0, self._class_name, APP_NAME, 0, 0, 0, 0, 0, None, None, hinst, None
            )
            if not self.hwnd:
                log.error(
                    "終了の知らせを受ける窓を作れません（%d）", ctypes.get_last_error()
                )
                return
        finally:
            self._ready.set()
        msg = wt.MSG()
        while True:
            got = self._u.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if got <= 0:
                break
            self._u.TranslateMessage(ctypes.byref(msg))
            self._u.DispatchMessageW(ctypes.byref(msg))
        if got < 0:
            log.warning(
                "終了の知らせの受け取りが止まりました（%d）。以後は15分の幅で見分けます",
                ctypes.get_last_error(),
            )
        self.hwnd = None


def run_daemon() -> int:
    """1分ごとにセッションを記録し、起動直後に前回分があれば復元画面を出す。"""
    lock = single_instance("daemon")
    if lock is None:
        log.info("常駐は既に動いています。終了します。")
        return 0
    run_id = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    logon = current_logon()
    log.info("常駐を開始しました（run=%s, logon=%s）", run_id, logon.key)
    # 状態ファイルが読めるまで記録を始めない（空で始めると、あとの保存で記録を消すため）
    while True:
        try:
            state = load_state()
            break
        except StateUnavailable as e:
            log.error("%s。%d 秒後に読み直します", e, TICK_SECONDS)
            time.sleep(TICK_SECONDS)
    state["daemon"] = {
        "pid": os.getpid(),
        "created": psutil.Process(os.getpid()).create_time(),
    }
    try:
        log_previous_ending(state, run_id, logon)
    except Exception:  # ログのためだけなので、記録が壊れていても常駐は止めない
        log.exception("前回の終了の様子をログに出せませんでした")
    # rec は tick の中で呼ばれる時には在る
    rec = DaemonRecorder(
        state, run_id, logon, lambda st, live, now: daemon_offer(rec, st, live, now)
    )
    if not EndSessionWatcher(rec.on_ending, rec.on_cancelled).start():
        log.warning("終了の知らせを受けられません。15分の幅で前回分を見分けます")
    while True:
        try:
            rec.tick()
        except Exception:  # 常駐は止めない。原因はログで追う
            log.exception("記録に失敗しました")
        time.sleep(TICK_SECONDS)


def log_previous_ending(state: dict, run_id: str, logon: LogonInfo | None) -> None:
    """前回の常駐が終了の知らせを受けていれば、知らせと最後の記録の差をログに出す。

    本物の再起動で、claude と常駐のどちらが先に止まるか（差が猶予の3分に収まるか）を
    測るため。
    """
    runs = state.get("runs", {})
    prev = previous_run(runs, run_id, logon, time.time())
    run = runs.get(prev) or {}
    if run.get("ending_at"):
        log.info(
            "前回（%s）の終了の知らせ: 最後の記録の %.0f 秒後・最後にセッションを見た"
            "%.0f 秒後",
            prev,
            run["ending_at"] - (run.get("last_tick") or run["ending_at"]),
            run["ending_at"] - (run.get("last_live") or run["ending_at"]),
        )
    elif prev:
        log.info("前回（%s）は終了の知らせを受けていません", prev)


class DaemonRecorder:
    """常駐の記録の1回分と、終了の知らせの処理（試験できるよう run_daemon から分けた）。

    記録（1分ごと・主スレッド）と終了の知らせ（窓のスレッド）が同時に state を
    書かないよう、鍵で守る。プロセスの走査は鍵の外で行う（鍵を持つと知らせの処理を
    待たせ、Windows に「終了を妨げている」とみなされるため）。
    """

    # 知らせの処理で鍵を待つ長さ。Windows は約5秒応えないアプリを終了を妨げる側に載せる
    LOCK_WAIT_SECONDS = 1.0
    # 復元画面が中で失敗したときに出し直す回数（毎回落ちる画面を出し続けないため）
    MAX_RELAUNCH = 1

    def __init__(
        self,
        state: dict,
        run_id: str,
        logon: LogonInfo,
        offer,
        live_fn=None,
        state_path: str | None = None,
        clock=time.time,
    ):
        import threading

        self.state = state
        self.run_id = run_id
        self.logon = logon
        self._offer = offer  # offer(state, live, now) -> 画面を出したか
        # 1回の記録ごとに別口座の作業場の設定を1度読み直す（設定を変えても常駐を起こし直さずに効く）
        self._live_fn = live_fn or (lambda: current_live(load_trial_conf()))
        self._path = state_path or STATE_PATH
        self._clock = clock
        self.lock = threading.Lock()
        self.offer_done = False
        self._launch: OfferLaunch | None = None  # 出した復元画面（終わり方を見る）
        self._relaunches = 0
        # pywebview 版の画面が中で失敗した。以後このログオンでは tkinter 版で出す
        # （WebView2 が壊れた PC で、復元画面が一度も出ない、を防ぐ）
        self.web_failed = False

    def tick(self) -> bool:
        """1回分記録する。止めている最中なら何もしない。記録したら True。"""
        with self.lock:
            if ending_paused(self.state, self.run_id, self._clock()):
                return False
        live = self._live_fn()
        with self.lock:
            now = self._clock()
            # 走査の間に終了の知らせが来ていたら、その後の様子は書かない
            if ending_paused(self.state, self.run_id, now):
                return False
            record_tick(self.state, live, self.run_id, now, self.logon.key)
            save_json(self._path, self.state)
            self._check_launch()
            if not self.offer_done:
                launched = self._offer(self.state, live, now)
                self.offer_done = True  # 画面を出せたか、出す必要が無かったときだけ
                if isinstance(launched, OfferLaunch):
                    self._launch = launched
            return True

    def _check_launch(self) -> None:
        """出した復元画面が中で失敗していたら「出した」を取り消し、1回だけ出し直す。

        鍵の中で呼ぶ（poll は待たないので知らせの処理を待たせない）。
        """
        launch = self._launch
        if launch is None or not launch.finished():
            return
        self._launch = None
        code = launch.failed_code()
        if code is None:
            return
        if code != GUI_FAILED_CODE:
            tb = launch.traceback_text()
            if not tb:
                # 外から閉じられた（タスクマネージャー等は 1）。人の意図なので出し直さない
                log.info(
                    "復元画面が終了コード %s で終わりました（出し直しません）", code
                )
                return
            # 画面のログを書く前に落ちた（resumer.py の構文エラー等）。原因を写して出し直す
            log.error(
                "復元画面が起動の途中で落ちました（終了コード %s）:\n%s", code, tb
            )
        offered = self.state.get("offered_runs", [])
        if launch.tag in offered:
            offered.remove(launch.tag)
        if launch.web:
            self.web_failed = True
        if self._relaunches < self.MAX_RELAUNCH:
            # 保存は出し直しの側（maybe_offer_restore）で行う。鍵の中の保存を増やさない
            self._relaunches += 1
            self.offer_done = False
            log.warning(
                "復元画面が途中で失敗しました（終了コード %s）。もう一度出します%s",
                code,
                "（pywebview 版だったので tkinter 版で）" if launch.web else "",
            )
        else:
            save_json(self._path, self.state)
            log.error(
                "出し直した復元画面も途中で失敗しました。原因はこのログの直前の"
                "例外を見てください（例外が無ければ Python・tk の異常終了）。"
                "デスクトップの「Claudeセッション復元」から開けます"
            )

    def on_ending(self) -> None:
        """終了の知らせ。新しく見に行かず（時間がかかる）、最後の記録で締める。

        直前の記録は1分以内なので、猶予の3分に収まる。鍵を取れない・書けないときは
        印が無いだけで、従来の15分の幅で見分けられる。
        """
        if not self.lock.acquire(timeout=self.LOCK_WAIT_SECONDS):
            log.warning("終了の知らせを受けましたが、記録中のため印を書けませんでした")
            return
        try:
            if self.run_id not in self.state.get("runs", {}):
                return  # まだ1回も記録していない（前回分には選ばれないので不要）
            if self.state["runs"][self.run_id].get("ending_at"):
                return  # 止めている最中の2回目の知らせ
            mark_ending(self.state, self.run_id, self._clock())
            # やり直さない（待つと終了を妨げる）
            save_json(self._path, self.state, retries=1)
            log.info("終了の知らせを受けました。記録を止めます")
        finally:
            self.lock.release()

    def on_cancelled(self) -> None:
        """終了の取りやめ。印を外して記録を再開する。"""
        if not self.lock.acquire(timeout=self.LOCK_WAIT_SECONDS * 5):
            return  # 外せなくても、ENDING_STALE で再開する
        try:
            if clear_ending(self.state, self.run_id):
                save_json(self._path, self.state)
                log.info("終了が取りやめられました。記録を再開します")
        finally:
            self.lock.release()


def daemon_offer(
    rec: DaemonRecorder, st: dict, live: list, now: float
) -> "OfferLaunch | bool":
    """常駐が記録のたびに呼ぶ申し出。pywebview 版が一度失敗したら tkinter 版で出す。"""
    return maybe_offer_restore(
        st,
        {s.session_id for s in live},
        now,
        rec.logon,
        {s.name for s in live if s.name},
        web=STARTUP_GUI_WEB and not rec.web_failed,
    )


def offer_tag(prev: str | None, logon: LogonInfo | None) -> str:
    """「前回分 × ログオン」の印。ログオンを見分けられないときは前回分だけで見分ける。

    常駐の ID を使わないのは、同じログオン中に常駐を起動し直すたびに印が変わり、
    同じ前回分の画面が何度も出てしまうため（4回目の評価で見つかった）。
    """
    if logon and logon.key:
        return f"{prev}@{logon.key}"
    if logon and logon.time:
        return f"{prev}@t{int(logon.time)}"
    return f"{prev}"


def maybe_offer_restore(
    state: dict,
    running: set[str],
    now: float,
    logon: LogonInfo | None = None,
    running_names: set[str] | None = None,
    web: bool | None = None,
) -> "OfferLaunch | bool":
    """前回終了時に動いていて、いま動いていないセッションがあれば復元画面を出す。

    web: pywebview 版で出すか（None なら STARTUP_GUI_WEB）。

    「出した」は「前回分 × いまのログオン」ごとに記録する。同じログオン中に常駐を
    起動し直しても二度は出さないが、前回分を戻さずにもう一度再起動したときは、
    次のログオンでまた出す。
    画面を起動できてから「出した」と記録する（記録だけ残って画面が出ない、を防ぐ）。
    起動した画面が中で失敗した場合（mainloop の前の例外。GUI_FAILED_CODE で終わる）は、
    常駐（DaemonRecorder）が次の記録で見て取り消し、1回だけ出し直す。
    戻り値: 画面を出したら OfferLaunch（真）、出さなければ False。
    """
    cands, prev, _ = classify(state, running, now, logon)
    # 画面（gather_candidates）と同じく、いまの設定で再開できる記録だけを候補にする
    conf = load_trial_conf()
    cands = [c for c in cands if resumable_here(c.record, conf)]
    # 同じ名前のものがすでに動いている（起こし直し済み）候補だけなら画面を出さない
    uncheck_name_running(cands, running_names or set())
    todo = [c for c in cands if c.checked]
    offered = state.setdefault("offered_runs", [])
    tag = offer_tag(prev, logon)
    # 古い版の記録（前回分の ID だけ）も「出した」とみなす（更新直後に二重に出さないため）
    if not prev or not todo or tag in offered or prev in offered:
        return False
    if web is None:
        web = STARTUP_GUI_WEB
    log.info(
        "前回分 %d 件の復元画面を出します（%s%s）",
        len(todo),
        tag,
        "・pywebview 版" if web else "",
    )
    # 子が resumer.py 自体を読み込めない（構文エラー等）と、ログを書く前に落ちる。
    # pythonw には stderr が無いので、Python が出す Traceback をファイルで受ける
    err_path = os.path.join(DATA_DIR, GUI_STDERR_NAME)
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        err = open(err_path, "w", encoding="utf-8")
    except OSError:
        err, err_path = None, ""
    try:
        proc = subprocess.Popen(
            # 既定は pywebview 版。予備の tkinter 版は --tk で明示する
            [pythonw_exe(), os.path.abspath(__file__), "gui", "--startup"]
            + (["--web"] if web else ["--tk"]),
            close_fds=True,
            stderr=err if err else subprocess.DEVNULL,
            # 受け皿を utf-8 で読むため（指定が無いと子は cp932 で書く）。画面が起こす
            # claude 等にも継承されるが、~/.claude/settings.json の env と同じ値なので無害
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
    finally:
        if err:
            err.close()
    state["offered_runs"] = (offered + [tag])[-50:]
    save_json(STATE_PATH, state)
    return OfferLaunch(proc, tag, err_path, web=web)


# 常駐が出す復元画面を pywebview 版（gui --startup --web）にするか。切り替えの条件
# （README の決定事項・2026-11-28）がそろったので 2026-12-01 に True にした。戻すときは False
# ＝tkinter 版。pywebview 版が中で失敗したら（WebView2 が無い等）出し直しは tkinter 版で行う
STARTUP_GUI_WEB = True

# 復元画面が中の例外で終わったときの終了コード（resumer_gui.run_gui）。タスクマネージャー
# 等で外から閉じたときの 1 と分け、常駐はこのコードのときだけ出し直す
GUI_FAILED_CODE = 3
# 常駐が出した復元画面の stderr の受け皿（DATA_DIR の下・出すたびに書き直す）
GUI_STDERR_NAME = "gui_stderr.log"
# 手で開いた画面が起こした予備の stderr の受け皿（常駐の受け皿を書き消さないよう別にする）
GUI_STDERR_MANUAL_NAME = "gui_stderr_manual.log"
# 受け皿からログへ写す上限（Traceback の末尾が原因なので末尾を残す）
GUI_STDERR_MAX = 4000
# Python が落ちるときに最後に書く行（「SyntaxError: …」「ModuleNotFoundError: …」等）
_EXCEPTION_LINE = re.compile(r"^[A-Za-z_][\w.]*(Error|Exception)(:|$)")


class OfferLaunch:
    """出した復元画面のプロセスと「出した」の印（真として扱う）。

    常駐が次の記録で終わり方を見て、中で失敗していたら印を取り消すために返す。
    """

    def __init__(self, proc, tag: str, stderr_path: str = "", web: bool = False):
        self.proc = proc
        self.tag = tag
        self.stderr_path = stderr_path
        self.web = web  # pywebview 版で出したか（失敗したら tkinter 版で出し直す）

    def traceback_text(self) -> str:
        """子が stderr に残した例外の表示（無ければ空）。

        resumer.py 自体を読み込めずに落ちたとき（構文エラー等）は Python が
        例外を書いて 1 で終わる。起動した本体の構文エラーは Traceback の見出しが
        付かず「SyntaxError: …」で終わる（10/25 実測）ので、最後の行で見分ける。
        タスクマネージャー等で外から閉じたときは何も書かれない。
        """
        if not self.stderr_path:
            return ""
        try:
            with open(self.stderr_path, encoding="utf-8", errors="replace") as fp:
                text = fp.read().strip()
        except OSError:
            return ""
        if not text or not _EXCEPTION_LINE.match(text.splitlines()[-1]):
            return ""
        return text[-GUI_STDERR_MAX:]

    def failed_code(self) -> int | None:
        """0 以外で終わっていたらその終了コード。動いている・0 で終わったなら None。

        画面は「出すものが無い」「既に開いている」「閉じた」のどれも 0 で終わり、
        中で例外が起きたら GUI_FAILED_CODE、外から閉じられたら 1 等で終わる。
        mainloop の中（ボタンの処理等）の例外は tk が飲み込むので、ここには現れない。
        """
        poll = getattr(self.proc, "poll", None)
        code = poll() if poll else None
        return code if code else None

    def finished(self) -> bool:
        poll = getattr(self.proc, "poll", None)
        return poll is None or poll() is not None


# ---------------------------------------------------------------------------
# 登録（ログオン時の常駐・ショートカット）
# ---------------------------------------------------------------------------

DESKTOP_LINK = "Claudeセッション復元.lnk"
STARTUP_LINK = "Claudeセッション復元（常駐）.lnk"
# ログオンと同時に常駐を起こすタスク。スタートアップのフォルダは Windows が遅らせ、
# 実測でログオンから4分10秒遅れた（2026-10-10）。その間に開いた画面は記録が無い
LOGON_TASK = r"\session-resumer\ClaudeSessionResumer"
# 以前の版が登録していた場所（Anthropic 製に見えうるので 2026-12-03 に移した）。
# install は新しい場所へ登録できてから外し、uninstall は新旧とも外す
LEGACY_LOGON_TASKS = (r"\Claude\ClaudeSessionResumer",)


def build_logon_task_xml(user: str, command: str, arguments: str, workdir: str) -> str:
    """ログオン時に常駐を起こすタスクの定義（自分のユーザーの対話トークン・普通の権限）。"""
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>claude-session-resumer の常駐（Claude Code のセッションを記録し、ログオン時に復元画面を出す）</Description></RegistrationInfo>
  <Triggers><LogonTrigger><Enabled>true</Enabled><UserId>{_xml_escape(user)}</UserId></LogonTrigger></Triggers>
  <Principals><Principal id="Author"><UserId>{_xml_escape(user)}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>6</Priority>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec><Command>{_xml_escape(command)}</Command><Arguments>{_xml_escape(arguments)}</Arguments><WorkingDirectory>{_xml_escape(workdir)}</WorkingDirectory></Exec>
  </Actions>
</Task>
"""


def register_logon_task(pyw: str, script: str) -> str:
    """ログオン時の常駐をタスクとして登録する。失敗したら理由を返す（成功なら空）。"""
    xml = os.path.join(DATA_DIR, "logon_task.xml")
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(xml, "w", encoding="utf-16") as fp:
            fp.write(
                build_logon_task_xml(
                    _current_user_name(), pyw, f'"{script}" daemon', HERE
                )
            )
        _schtasks(["/create", "/tn", LOGON_TASK, "/xml", xml, "/f"])
        return ""
    except (OSError, LaunchError) as e:
        return str(e)
    finally:
        try:
            os.remove(xml)
        except OSError:
            pass


def remove_logon_tasks(names) -> tuple[list[str], list[tuple[str, str]]]:
    """ログオン時の常駐のタスクを外す。

    Returns:
        (外せたものの名前, 在るのに外せなかったものの (名前, 理由))。
        登録されていないもの（問い合わせで見つからないもの）は、どちらにも入れない。
    """
    removed, failed = [], []
    for name in names:
        try:
            _schtasks(["/query", "/tn", name])
        except LaunchError:
            continue  # 登録されていない
        try:
            _schtasks(["/delete", "/tn", name, "/f"])
        except LaunchError as e:
            # 在るのに外せない（アクセス拒否・時間切れ等）。黙ると、取り消せたと思われたまま
            # 次のログオンで常駐が起きる
            failed.append((name, str(e)))
            continue
        removed.append(name)
    return removed, failed


def _run_powershell(script: str) -> subprocess.CompletedProcess:
    enc = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-EncodedCommand", enc],
        capture_output=True,
        creationflags=CREATE_NO_WINDOW,
    )


def _ps_quote(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def create_shortcut(link: str, target: str, args: str, desc: str, icon: str) -> None:
    script = (
        "$s=(New-Object -ComObject WScript.Shell).CreateShortcut("
        f"{_ps_quote(link)});"
        f"$s.TargetPath={_ps_quote(target)};"
        f"$s.Arguments={_ps_quote(args)};"
        f"$s.WorkingDirectory={_ps_quote(HERE)};"
        f"$s.Description={_ps_quote(desc)};"
        f"$s.IconLocation={_ps_quote(icon)};"
        "$s.Save()"
    )
    res = _run_powershell(script)
    if res.returncode != 0 or not os.path.exists(link):
        raise RuntimeError(
            f"ショートカットを作れませんでした: {link}\n"
            + res.stderr.decode("utf-8", "replace")
        )


def special_folder(name: str) -> str:
    res = _run_powershell(
        f"[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        f"[Environment]::GetFolderPath('{name}')"
    )
    path = res.stdout.decode("utf-8", "replace").strip()
    if not path:
        raise RuntimeError(f"{name} フォルダの場所が分かりませんでした。")
    return path


def install() -> int:
    """ログオン時の常駐とデスクトップのショートカットを作り、常駐を起動する。"""
    pyw = pythonw_exe()
    script = os.path.abspath(__file__)
    icon = find_claude_exe() + ",0"
    startup = os.path.join(special_folder("Startup"), STARTUP_LINK)
    desktop = os.path.join(special_folder("Desktop"), DESKTOP_LINK)
    why = register_logon_task(pyw, script)
    if not why:
        # 以前の版の場所に残るタスクは、新しい場所へ登録できてから外す（ログオン時の起動を
        # 途切れさせない。残すと次のログオンで常駐を2度起こしにいく）
        removed, failed = remove_logon_tasks(LEGACY_LOGON_TASKS)
        for name in removed:
            print(f"以前の版のタスクを外しました: {name}")
        for name, reason in failed:
            print(
                f"以前の版のタスクを外せませんでした: {name}（{reason}）。"
                "タスクスケジューラから手で無効にするか削除してください"
                "（残っていても常駐は1つしか動きません）"
            )
        # タスクで起こすので、遅れて二度目を起こすスタートアップのショートカットは外す
        # （常駐は1つしか動かないので害は無いが、どちらで動いているか紛らわしい）
        if os.path.exists(startup):
            os.remove(startup)
        where = f"タスクスケジューラ {LOGON_TASK}（ログオンと同時に起動）"
    else:
        # タスクを登録できない環境では、従来どおりスタートアップから起こす（遅れることがある）
        create_shortcut(
            startup,
            pyw,
            f'"{script}" daemon',
            "Claude Code のセッションを記録し、ログオン時に復元画面を出します",
            icon,
        )
        where = (
            f"{startup}（タスクを登録できなかったため。ログオンから数分遅れることがあります。"
            f"理由: {why}）"
        )
    create_shortcut(
        desktop,
        pyw,
        f'"{script}" gui',
        "Claude Code のセッションを選んで復元します",
        icon,
    )
    subprocess.Popen([pyw, script, "daemon"], close_fds=True)
    print("登録しました。")
    print(f"  ログオン時の常駐 : {where}")
    print(f"  デスクトップ     : {desktop}")
    print("常駐を起動しました（既に動いていれば何もしません）。")
    return 0


def uninstall() -> int:
    """登録を外す（記録 state.json は残す）。常駐は次回ログオンから起動しない。"""
    # 登録されていないもの（スタートアップのショートカットで動かしていた等）は飛ばす
    removed, failed = remove_logon_tasks((LOGON_TASK,) + LEGACY_LOGON_TASKS)
    for name in removed:
        print(f"外しました: タスク {name}")
    for name, reason in failed:
        print(
            f"タスクを外せませんでした: {name}（{reason}）。"
            "このままでは次のログオンで常駐が起動します。"
            "タスクスケジューラから手で削除してください"
        )
    for link in (
        os.path.join(special_folder("Startup"), STARTUP_LINK),
        os.path.join(special_folder("Desktop"), DESKTOP_LINK),
    ):
        if os.path.exists(link):
            os.remove(link)
            print(f"外しました: {link}")
    print(
        "動いている常駐は、サインアウトか再起動まで残ります"
        "（すぐ止める方法と、残る記録の置き場は README の「導入」にあります）。"
    )
    return 1 if failed else 0


# ---------------------------------------------------------------------------
# 一覧・画面なし復元（確認用・自動化用）
# ---------------------------------------------------------------------------


def fmt_time(ts: float | None) -> str:
    if not ts:
        return "-"
    return dt.datetime.fromtimestamp(ts).strftime("%m/%d %H:%M")


def cmd_list() -> int:
    ov = gather_candidates()
    print(
        f"記録: {'動いています' if ov.daemon_ok else '止まっています'}"
        f"（最終 {fmt_time(ov.last_tick)}）"
    )
    print(f"前回の常駐: {ov.prev_run or '-'}（終了時の記録 {fmt_time(ov.prev_end)}）")
    print(f"実行中で除外: {len(ov.running_ids)} 件")
    names = ov.running_names | recently_launched_names(time.time())
    # 一覧は全件の題名と引数（権限モード）を出すので全件を読む。場所は表で1回だけ探す
    index = TranscriptIndex()
    infos = {
        c.record["session_id"]: read_transcript(
            c.record["session_id"], record_projects_dir(c.record), index
        )
        for c in ov.candidates
    }
    # チェック済みのものは restore と同じ順で名前の重なりを見る（同じ名前が2件あれば
    # 2件目は名前なしで開く。10回目の評価）
    # restore と同じく、開ける行（会話ログとフォルダがある）だけで名前の重なりを見る
    checked = [
        c
        for c in ov.candidates
        if c.checked
        and infos[c.record["session_id"]].path
        and os.path.isdir(c.record.get("cwd", ""))
    ]
    plan = plan_args(
        [(c.record, infos[c.record["session_id"]]) for c in checked], names
    )
    planned = {c.record["session_id"]: a for c, a in zip(checked, plan)}
    for c in ov.candidates:
        info = infos[c.record["session_id"]]
        mark = "[x]" if c.checked else "[ ]"
        same = " 同じ名前が稼働中" if name_running(c.record, names) else ""
        group = "前回終了時" if c.group == GROUP_LAST else "以前に終了"
        ws = c.record.get("win_session")
        where = "裏(0)" if ws == 0 else f"画面({ws if ws is not None else '?'})"
        managed = " 管理" if companion_managed(c.record) else ""
        print(
            f"{mark} {group} {where}{managed}{same} {fmt_time(c.record.get('last_seen'))} "
            f"{tab_title(c.record, info)}  {c.record.get('cwd')}"
        )
        args = planned.get(c.record["session_id"]) or resume_args(c.record, info, names)
        print("      claude " + subprocess.list2cmdline(args))
    return 0


def cmd_restore() -> int:
    ov = gather_candidates()
    items = []
    names = ov.running_names | recently_launched_names(time.time())
    same = [
        c
        for c in ov.candidates
        if c.group == GROUP_LAST and not c.checked and name_running(c.record, names)
    ]
    index = TranscriptIndex()
    for c in ov.candidates:
        if not c.checked:
            continue
        info = read_transcript(
            c.record["session_id"], record_projects_dir(c.record), index
        )
        if info.path and os.path.isdir(c.record.get("cwd", "")):
            items.append((c.record, info))
    if same:
        print(
            f"前回分のうち {len(same)} 件は、同じ名前のセッションがすでに動いているので"
            "開きません（同じ作業を二重に動かさないため）。開くときは復元画面から。"
        )
    if not items:
        if not same:
            print("前回の終了時に動いていて、いま止まっているセッションはありません。")
        return 0
    print(launch(items, ov.running_ids, ov.running_names).message)
    return 0


def main(argv: list[str] | None = None) -> int:
    setup_logging()
    p = argparse.ArgumentParser(description=APP_TITLE)
    sub = p.add_subparsers(dest="cmd")
    g = sub.add_parser("gui", help="復元画面を開く")
    g.add_argument("--startup", action="store_true", help="ログオン時の自動表示")
    g.add_argument(
        "--tk",
        action="store_true",
        help="予備の tkinter 版の画面で開く（WebView2 が使えないとき）",
    )
    # 既定が pywebview 版になる前の呼び方（古い常駐・台本）。受け付けるだけ
    g.add_argument("--web", action="store_true", help=argparse.SUPPRESS)
    sub.add_parser("daemon", help="常駐して記録する")
    sub.add_parser("list", help="復元候補を表示する")
    sub.add_parser("restore", help="前回終了時に動いていたものを画面なしで復元する")
    sub.add_parser("install", help="ログオン時の常駐とショートカットを登録する")
    sub.add_parser("uninstall", help="登録を外す")
    ad = sub.add_parser(
        "adopt", help="（内部用）起こした claude を連携アプリの台帳へ取り込む"
    )
    ad.add_argument("pids", nargs="+", type=int)
    nt = sub.add_parser(
        "notify", help="（内部用）起こしたセッションへ復元後の知らせを送る"
    )
    nt.add_argument("pids", nargs="+", type=int)
    a = p.parse_args(argv)
    if a.cmd == "adopt":
        return cmd_adopt(a.pids)
    if a.cmd == "notify":
        return cmd_notify(a.pids)
    if a.cmd == "daemon":
        return run_daemon()
    if a.cmd == "list":
        return cmd_list()
    if a.cmd == "restore":
        return cmd_restore()
    if a.cmd == "install":
        return install()
    if a.cmd == "uninstall":
        return uninstall()
    startup = getattr(a, "startup", False)
    # 今の常駐は --web か --tk を必ず付ける。--startup だけの呼び出しは、既定が
    # tkinter 版だった頃の常駐（更新前から動いているもの）が予備を求めたもの
    tk = getattr(a, "tk", False) or (startup and not getattr(a, "web", False))
    try:
        if tk:
            from resumer_gui import run_gui  # tkinter は画面を出すときだけ読む
        else:
            from resumer_webgui import run_gui  # 画面の本線（WebView2）
    except Exception:
        # 更新途中の構文エラー等。外から閉じた（1）と分けて、常駐に出し直させる
        log.exception("復元画面を読み込めませんでした")
        code = GUI_FAILED_CODE
    else:
        code = run_gui(startup=startup)
    if code == GUI_FAILED_CODE and not tk and not startup:
        # 手で開いた画面。ログオン時（--startup）は常駐が出し直すので、ここでは手で
        # 開いたときだけ予備の tkinter 版を別のプロセスで出す（WebView2 が無い PC 等）
        return relaunch_tk_gui()
    return code


def relaunch_tk_gui() -> int:
    """pywebview 版が失敗したとき、予備の tkinter 版を別のプロセスで開く。"""
    log.warning("復元画面を予備の tkinter 版で開き直します")
    # 予備が resumer.py を読み込む前に落ちたときの Traceback を受け皿に残す
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        path = os.path.join(DATA_DIR, GUI_STDERR_MANUAL_NAME)
        err = open(path, "w", encoding="utf-8")
    except OSError:
        err = None
    try:
        subprocess.Popen(
            [pythonw_exe(), os.path.abspath(__file__), "gui", "--tk"],
            close_fds=True,
            stderr=err if err else subprocess.DEVNULL,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
    except OSError:
        log.exception("予備の tkinter 版を起動できませんでした")
        return GUI_FAILED_CODE
    finally:
        if err:
            err.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
