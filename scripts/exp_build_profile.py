"""一次性实验脚本：用现有 build_profile 生成 CreatorReference 档案。

不修改生产代码。仅服务于 CreatorReference 核心价值验证实验。
输入：data/raw/_exp_creator_ref/notes.json（采集所得）
输出：data/raw/_exp_creator_ref/profile.json
"""

from __future__ import annotations

import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.models.schemas import CollectionEvidence, CreatorSampleRef
from app.services.style_analyst import build_profile

HOMEPAGE = "https://www.xiaohongshu.com/user/profile/5ef1f0d60000000001001254"
CREATOR_ID = "5ef1f0d60000000001001254"
CREATOR_NAME = "巳柊"

BASE_DIR = pathlib.Path("data/raw/_exp_creator_ref")

# 只保留历史 / 文学 / 读书书评类样本，排除健身、数码测评、访谈、哲思随笔。
# 依据：本实验验证的是「书评类叙事方法」，非书评内容不应进入分析依据。
BOOK_REVIEW_TITLES = {
    "真理依然有效：从浪漫到批判的德国文学理论",
    "比文必读经典，道与逻各斯修订版出来",
    "现代社会的“失去”，明天真的更好吗？",
    "淘金，苦力，与华人移民史",
    "伊格尔顿文学理论经典新译本！",
    "文科硕博，开学第一本就读它吧",
}


def main() -> int:
    notes = json.loads((BASE_DIR / "notes.json").read_text(encoding="utf-8"))
    picked = [n for n in notes if (n.get("title") or "") in BOOK_REVIEW_TITLES]
    print("total collected:", len(notes), "| book-review picked:", len(picked))
    if len(picked) < 3:
        print("ABORT 有效书评样本不足")
        return 2

    samples = []
    bodies = {}
    for n in picked:
        nid = n["note_id"]
        samples.append(
            CreatorSampleRef(
                note_id=nid,
                url=n["url"],
                title=n.get("title") or "",
                author=n.get("author") or None,
                publish_time=n.get("publish_time") or None,
                source="homepage_list",
                author_verified=True,
                body_ok=True,
                comments_ok=False,
                usable_as_strong_evidence=True,
            )
        )
        bodies[nid] = n.get("content") or ""

    collection = CollectionEvidence(
        homepage_visit="opened",
        list_extract="extracted",
        urls_extracted=len(notes),
        body_ok=len(picked),
        body_fail=len(notes) - len(picked),
        comments_ok=0,
        comments_fail=0,
        sample_source="homepage_list",
        author_verified_count=len(picked),
        author_unverified_count=0,
        sample_time_range="2026-09-19 ~ 2026-10-14",
        coverage_notes=(
            f"主页共抽出 {len(notes)} 篇，其中 {len(picked)} 篇为历史/文学/读书书评类，"
            "作为本次档案分析依据；健身、数码测评、访谈与哲思随笔类样本已排除。"
            "评论文本未采集（Playwright 详情页无评论正文）。"
        ),
        scroll_rounds_used=5,
        max_urls=30,
        max_deep_reads=len(picked),
    )

    profile = build_profile(
        profile_id="exp_yijiao_20261204",
        homepage_url=HOMEPAGE,
        creator_id=CREATOR_ID,
        creator_name=CREATOR_NAME,
        samples=samples,
        collection=collection,
        bodies=bodies,
        profile_name="巳柊 历史文学书评参考（实验）",
    )
    out = BASE_DIR / "profile.json"
    out.write_text(
        json.dumps(profile.model_dump(mode="json"), ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    print("SAVED ->", out)
    print("confidence:", profile.overall_confidence)
    return 0


if __name__ == "__main__":
    sys.exit(main())
