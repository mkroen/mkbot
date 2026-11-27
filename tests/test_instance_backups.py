from contextlib import closing
from pathlib import Path

import pytest

from mkbot.domain.errors import Conflict
from mkbot.runtime.kernel import Kernel
from mkbot.storage.backups import BackupStore


def test_snapshot_backup_verify_and_restore(tmp_path, clock):
    data_dir = tmp_path / "instance"
    archive_dir = tmp_path / "backups"
    restored_dir = tmp_path / "restored"

    with closing(Kernel(data_dir, clock)) as k:
        chat_id = k.chat.create("日常闲聊")["id"]
        asset = k.assets.store(chat_id, "notes.txt", "今日笔记内容".encode())
        store = BackupStore(archive_dir, clock)
        assert store.status()["latest"] is None

        saved = store.capture(data_dir)
        assert len(saved["point"]) == 64
        assert saved["assets_count"] == 1

        verified = store.verify(saved["point"])
        assert verified["point"] == saved["point"]

        with pytest.raises(Conflict):
            store.verify("0" * 64)

        result = store.restore(restored_dir, expected=saved["point"])
        assert result["paused"] is True
        assert Path(result["destination"]) == restored_dir.resolve()

    with closing(Kernel(restored_dir, clock)) as reopened:
        assert reopened.lifecycle.state()["paused"] is True
        assert reopened.chat.get(chat_id)["title"] == "日常闲聊"
        assert reopened.assets.read(asset["id"], chat_id).decode("utf-8") == "今日笔记内容"
