# 子Botプール: リース割当・トークンの暗号化保存・所有者判定。
#
# discord には依存しない純ロジックだけを置く（単体テスト可能にするため）。
# 子Botクライアント自体の生成・ログインは cogs/child.py が担う。
#
# トークン保存:
#   環境変数 CHILD_TOKEN_ENCRYPTION_KEY が設定されている場合のみ、
#   data/child_tokens.json へ暗号化して保存する。未設定なら保存せず
#   メモリのみ（親再起動で子は消え、手動再登録が必要）。
#   暗号化は標準ライブラリのみで構成する:
#     鍵導出: scrypt（鍵素材は環境変数の文字列、ソルトはファイルに保存）
#     暗号化: HMAC-SHA256 をカウンタモードのキーストリームとして使う
#     認証:   encrypt-then-MAC（HMAC-SHA256、定数時間比較）
#   トークン平文はファイル・ログ・例外メッセージのいずれにも出さない。
import base64
import hashlib
import hmac
import json
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

# セッションキー: (guild_id, voice_channel_id)
SessionKey = tuple[int, int]

# 親自身を表す疑似子BotのID。子が0体のときのフォールバック用。
PARENT_CHILD_ID = 0


def owner_ids_from_env() -> set[int]:
    """ROOT_USER_IDS（カンマ区切り）と OWNER_ID から所有者ID集合を作る。

    cogs/dictionary.py の root 辞書編集権限と同じ判定に揃える。
    """
    ids: set[int] = set()
    for raw in os.getenv("ROOT_USER_IDS", "").split(","):
        raw = raw.strip()
        if raw.isdigit():
            ids.add(int(raw))
    owner_id = os.getenv("OWNER_ID", "").strip()
    if owner_id.isdigit():
        ids.add(int(owner_id))
    return ids


def is_owner(user_id: int, owner_ids: set[int] | None = None) -> bool:
    ids = owner_ids_from_env() if owner_ids is None else owner_ids
    return user_id in ids


@dataclass
class ChildEntry:
    """子Bot 1体分の状態。client / task は cogs 側が後から差し込む。"""

    child_id: int  # Discord のユーザーID（親フォールバックは 0）
    name: str
    token: str = field(repr=False)  # repr・ログに平文を出さない
    client: object | None = field(default=None, repr=False)
    task: object | None = field(default=None, repr=False)
    ready: bool = False
    # リース中のセッションキー。None なら空き。
    leased_to: SessionKey | None = None
    # 削除予約中（再生終了待ち）。新規リースの対象から外す。
    draining: bool = False

    @property
    def is_parent(self) -> bool:
        return self.child_id == PARENT_CHILD_ID

    def public_label(self) -> str:
        """ユーザー向け表示。名前とIDだけ（トークンは含めない）。"""
        if self.is_parent:
            return f"{self.name}（親・フォールバック）"
        return f"{self.name}（ID: {self.child_id}）"


class ChildPool:
    """子Botのリース割当を管理する。

    ルール:
    - 1つの子は同時に1セッション（ギルド×VC）にだけリースされる。
      Discord の「1Botは1ギルド1VCまで」制約を、ギルドをまたいでも
      安全側に倒して全体で1セッションに制限する。
    - 同じセッションへの再取得は同じ子を返す（冪等）。
    - 子が0体、または全て使用中のうち親フォールバックが空いていれば
      親自身を割り当てる。親も使用中なら None（呼び出し側でエラー表示）。
    """

    def __init__(self, parent_name: str = "親Bot") -> None:
        self._children: dict[int, ChildEntry] = {}
        self._parent = ChildEntry(
            child_id=PARENT_CHILD_ID, name=parent_name, token="", ready=True
        )

    # -- 登録・削除 ----------------------------------------------------
    def add(self, entry: ChildEntry) -> None:
        if entry.is_parent:
            raise ValueError("parent pseudo-child cannot be added")
        self._children[entry.child_id] = entry

    def get(self, child_id: int) -> ChildEntry | None:
        if child_id == PARENT_CHILD_ID:
            return self._parent
        return self._children.get(child_id)

    def remove(self, child_id: int) -> ChildEntry | None:
        if child_id == PARENT_CHILD_ID:
            return None
        return self._children.pop(child_id, None)

    def children(self) -> list[ChildEntry]:
        return list(self._children.values())

    def __len__(self) -> int:
        return len(self._children)

    # -- リース --------------------------------------------------------
    def lease_for(self, session: SessionKey) -> ChildEntry | None:
        """セッションにリース中の子を返す（無ければ None）。"""
        if self._parent.leased_to == session:
            return self._parent
        for entry in self._children.values():
            if entry.leased_to == session:
                return entry
        return None

    def acquire(self, session: SessionKey) -> ChildEntry | None:
        """セッション用に空き子を確保する。確保できなければ None。"""
        existing = self.lease_for(session)
        if existing is not None:
            return existing
        for entry in self._children.values():
            if entry.ready and not entry.draining and entry.leased_to is None:
                entry.leased_to = session
                return entry
        # フォールバック: 親自身（子0体でも従来通り動く）
        if self._parent.leased_to is None:
            self._parent.leased_to = session
            return self._parent
        return None

    def release(self, session: SessionKey) -> ChildEntry | None:
        entry = self.lease_for(session)
        if entry is not None:
            entry.leased_to = None
        return entry

    def release_child(self, child_id: int) -> None:
        entry = self.get(child_id)
        if entry is not None:
            entry.leased_to = None


# ----------------------------------------------------------------------
# トークンの暗号化保存
# ----------------------------------------------------------------------
_STORE_VERSION = 1
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1


def _derive_keys(passphrase: str, salt: bytes) -> tuple[bytes, bytes]:
    material = hashlib.scrypt(
        passphrase.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=64,
    )
    return material[:32], material[32:]


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out += hmac.new(
            enc_key, nonce + counter.to_bytes(8, "big"), hashlib.sha256
        ).digest()
        counter += 1
    return bytes(out[:length])


def encrypt_token(passphrase: str, token: str, salt: bytes) -> dict[str, str]:
    enc_key, mac_key = _derive_keys(passphrase, salt)
    nonce = secrets.token_bytes(16)
    plain = token.encode("utf-8")
    stream = _keystream(enc_key, nonce, len(plain))
    cipher = bytes(a ^ b for a, b in zip(plain, stream))
    tag = hmac.new(mac_key, nonce + cipher, hashlib.sha256).digest()
    return {
        "nonce": base64.b64encode(nonce).decode(),
        "cipher": base64.b64encode(cipher).decode(),
        "tag": base64.b64encode(tag).decode(),
    }


def decrypt_token(passphrase: str, record: dict[str, str], salt: bytes) -> str:
    enc_key, mac_key = _derive_keys(passphrase, salt)
    nonce = base64.b64decode(record["nonce"])
    cipher = base64.b64decode(record["cipher"])
    tag = base64.b64decode(record["tag"])
    expected = hmac.new(mac_key, nonce + cipher, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected):
        raise ValueError("child token record authentication failed")
    stream = _keystream(enc_key, nonce, len(cipher))
    return bytes(a ^ b for a, b in zip(cipher, stream)).decode("utf-8")


class ChildTokenStore:
    """暗号化した子トークンの永続化。鍵未設定なら保存しない。"""

    def __init__(
        self,
        path: str | Path = "data/child_tokens.json",
        passphrase: str | None = None,
    ) -> None:
        self.path = Path(path)
        if passphrase is None:
            passphrase = os.getenv("CHILD_TOKEN_ENCRYPTION_KEY", "")
        self._passphrase = passphrase.strip()

    @property
    def enabled(self) -> bool:
        return bool(self._passphrase)

    def save(self, entries: list[ChildEntry]) -> bool:
        """保存できたら True。鍵未設定なら何もせず False。"""
        if not self.enabled:
            return False
        salt = secrets.token_bytes(16)
        records = [
            {
                "child_id": e.child_id,
                "name": e.name,
                **encrypt_token(self._passphrase, e.token, salt),
            }
            for e in entries
            if not e.is_parent and e.token
        ]
        payload = {
            "version": _STORE_VERSION,
            "salt": base64.b64encode(salt).decode(),
            "children": records,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)
        return True

    def load(self) -> list[tuple[int, str, str]]:
        """(child_id, name, token) の一覧。鍵未設定・破損時は空。"""
        if not self.enabled or not self.path.exists():
            return []
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            salt = base64.b64decode(payload["salt"])
            result = []
            for record in payload.get("children", []):
                token = decrypt_token(self._passphrase, record, salt)
                result.append((int(record["child_id"]), str(record["name"]), token))
            return result
        except Exception:
            # 鍵違い・破損で親の起動を止めない。詳細（平文含む）は出さない。
            return []
