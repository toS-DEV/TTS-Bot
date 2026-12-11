"""JSON ファイルの安全な読み書き。

- 読み込み: 破損していたら元のファイルを ``.corrupt-<timestamp>`` へ
  退避してからデフォルト値を返す。破損ファイルを空の内容で上書きして
  証拠（と復旧の手がかり）を消さないための措置。
- 書き込み: 同一ディレクトリの一時ファイルへ書いて fsync してから
  ``os.replace`` で原子的に差し替える。途中で落ちても元のファイルは
  無傷で残る。
"""
import copy
import json
import logging
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

_module_logger = logging.getLogger("bot.json_store")


def load_json(
    path: str | Path,
    default: Any,
    logger: logging.Logger | None = None,
) -> Any:
    """JSON を読み込む。存在しない・読めない・破損時は default を返す。

    破損（JSON として解釈できない／UTF-8 として読めない）場合は、
    ファイルを ``<name>.corrupt-<timestamp>`` に退避してから default を
    返す。default は呼び出し側が書き換えても元のオブジェクトに影響
    しないよう、深いコピーを返す。
    """
    log = logger or _module_logger
    file_path = Path(path)

    if not file_path.exists():
        return copy.deepcopy(default)

    try:
        with file_path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        backup_path = _corrupt_backup_path(file_path)
        try:
            os.replace(file_path, backup_path)
        except OSError as move_error:
            # 退避に失敗しても default は返す。ただしこの状態で保存が
            # 走ると破損ファイルが上書きされるので、強めにログを残す。
            log.error(
                "破損したJSONの退避に失敗しました: %s (%s)。退避先候補: %s",
                file_path,
                move_error,
                backup_path,
            )
        else:
            log.error(
                "破損したJSONを退避しました: %s -> %s (原因: %s)",
                file_path,
                backup_path,
                e,
            )
        return copy.deepcopy(default)
    except OSError as e:
        log.error("JSONの読み込みに失敗しました: %s (%s)", file_path, e)
        return copy.deepcopy(default)


def _corrupt_backup_path(file_path: Path) -> Path:
    """退避先パスを作る。既存ファイルと衝突したら連番を付ける。"""
    timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
    candidate = file_path.with_name(f"{file_path.name}.corrupt-{timestamp}")
    counter = 1
    while candidate.exists():
        candidate = file_path.with_name(
            f"{file_path.name}.corrupt-{timestamp}-{counter}"
        )
        counter += 1
    return candidate


def save_json_atomic(path: str | Path, data: Any) -> None:
    """JSON を原子的に書き込む（一時ファイル -> fsync -> os.replace）。

    失敗時は一時ファイルを掃除して例外をそのまま送出する。元の
    ファイルは差し替えが成功するまで変更されない。
    """
    file_path = Path(path)
    parent = file_path.parent
    parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(
        dir=parent,
        prefix=f".{file_path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, file_path)
    except BaseException:
        # 書き込み・差し替えに失敗したら一時ファイルを残さない。
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    _fsync_dir(parent)


def _fsync_dir(directory: Path) -> None:
    """ディレクトリ自体を fsync して rename の永続化を図る（ベストエフォート）。"""
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)
