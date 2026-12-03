"""タスクスケジューラから呼ばれ、そのタスクの Windows セッションで claude をまとめて起動する起動役。

復元画面（デスクトップ＝セッション1）から、画面のないセッション0へ直接プロセスを
作ることはできない。そこで resumer が「S4U（セッション0・パスワード不要）」で動く
使い捨てのタスクを登録し、このスクリプトを走らせる。

    使い方: pythonw.exe task_launcher.py <要求ファイル.json>

要求ファイル: ``{"items": [{"argv": [...], "cwd": "..."}, ...], "response": "<応答ファイル>"}``
応答ファイル: ``{"win_session": 0, "results": [{"pid": 1234} | {"error": "..."}, ...]}``

このプロセスは起動報告を書いた直後に終了するため、起動した claude の親は死んだ pid を
指し、どのプロセスツリーにも属さない（起動元の巻き添えで落ちない）。
"""

import ctypes
import json
import os
import subprocess
import sys

# CREATE_NEW_CONSOLE | CREATE_NEW_PROCESS_GROUP
CREATION_FLAGS = 0x00000010 | 0x00000200


def current_win_session() -> int:
    """このプロセスが属する Windows セッション番号。"""
    sid = ctypes.c_ulong()
    ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid))
    return sid.value


def sanitized_env() -> dict:
    """CLAUDE で始まる環境変数を除く（残すと子セッション扱いになり、会話が記録されない）。"""
    return {k: v for k, v in os.environ.items() if not k.upper().startswith("CLAUDE")}


def write_response(path: str, payload: dict) -> None:
    """応答を一時ファイル経由で書く（読み手に書きかけを見せない）。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    os.replace(tmp, path)


def main() -> int:
    if len(sys.argv) != 2:
        return 2
    with open(sys.argv[1], encoding="utf-8") as f:
        request = json.load(f)
    results = []
    for item in request.get("items", []):
        try:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = subprocess.SW_HIDE
            proc = subprocess.Popen(
                item["argv"],
                cwd=item["cwd"],
                env=sanitized_env(),
                creationflags=CREATION_FLAGS,
                startupinfo=si,
                close_fds=True,
            )
            results.append({"pid": proc.pid})
        except Exception as e:  # 1件の失敗で残りを止めない。理由は応答で返す
            results.append({"error": f"{type(e).__name__}: {e}"})
    try:
        write_response(
            request["response"],
            {"win_session": current_win_session(), "results": results},
        )
    except OSError:
        # 起こしたあとで報告を書けなかった。呼び出し側が「起きているかもしれない」と
        # 分かるよう、起こす前の失敗（2）とは別の終了コードにする
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
