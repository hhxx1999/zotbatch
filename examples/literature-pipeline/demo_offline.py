"""Offline, synthetic Zotero snapshot -> knowledge vault -> read-only plan demo."""

from __future__ import annotations

import tempfile
from pathlib import Path

from zotbatch.kb import kb_search, sync_kb_vault
from zotbatch.organizer import OrganizeProposal, build_organize_plan
from zotbatch.zotero_local import ZoteroCollection, ZoteroLibraryItem, ZoteroLibrarySnapshot


def main() -> None:
    # These records are invented for the demo; no Zotero service or PDF is opened.
    collection_path = ["电化学", "方法"]
    snapshot = ZoteroLibrarySnapshot(
        reachable=True,
        raw_item_count=2,
        collections=[ZoteroCollection(key="COL00001", name="方法", full_path=collection_path)],
        items=[
            ZoteroLibraryItem(
                key="DEMO0001",
                title="电化学阻抗谱的等效电路拟合方法",
                year="2024",
                abstract="合成示例：讨论电化学阻抗谱与等效电路参数拟合。",
                collection_keys=["COL00001"],
                collection_paths=[collection_path],
                tags=["EIS"],
            ),
            ZoteroLibraryItem(
                key="DEMO0002",
                title="Synthetic review of electrochemical methods",
                year="2025",
            ),
        ],
    )

    with tempfile.TemporaryDirectory(prefix="zotbatch-offline-") as temp_dir:
        vault_dir = Path(temp_dir) / "vault"
        synced = sync_kb_vault(snapshot, vault_dir)
        assert synced["cards_written"] == 2
        assert synced["validation"]["ok"] is True
        print(f"建库：{synced['cards_written']} 张合成文献卡；校验通过")

        found = kb_search(vault_dir, "阻抗谱")
        hit = next(hit for hit in found["hits"] if hit["zot_key"] == "DEMO0001")
        assert hit["title"] == snapshot.items[0].title
        assert "阻抗谱" in hit["snippet"]
        print(f"检索：key={hit['zot_key']}｜标题={hit['title']}｜命中片段={hit['snippet']}")

        proposal = OrganizeProposal(
            item_key="DEMO0001",
            remove_collections=[collection_path],
            rationale="合成示例：尝试移出原集合",
        )
        plan = build_organize_plan(snapshot, [proposal], allow_move=False)
        assert plan.allow_move is False
        assert plan.executable_in_m1 is False
        assert plan.summary()["blocked_requires_allow_move"] == 1
        entry = plan.entries[0]
        assert entry.remove_collections == [collection_path]
        assert entry.status == "blocked_requires_allow_move"
        assert "--allow-move" in entry.reason
        print(f"只读阻断：key={entry.item_key}｜状态={entry.status}｜原因={entry.reason}")


if __name__ == "__main__":
    main()
