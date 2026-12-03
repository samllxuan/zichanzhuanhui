"""Build the administrator's handoff from current adopted pictures and latest opinions."""
from collections import defaultdict
import json


def pending_reviews(db, project=None):
    scope = "WHERE project=?" if project is not None else ""
    return db.execute(f"""WITH latest AS (
        SELECT asset,version,shared_variant,MAX(id) AS id FROM review_appearances {scope}
        GROUP BY project,asset,version,uid)
        SELECT r.project,r.id,latest.asset,latest.version,r.asset AS origin_asset,r.note,r.stamp,u.name AS reviewer,
               COALESCE(latest.shared_variant,json_extract(r.snapshot,'$.adopted.id'),
                        json_extract(r.snapshot,'$.adoptedVariantId'),v.old_variant) AS old_variant
        FROM latest JOIN reviews r USING(id) LEFT JOIN users u ON u.id=r.uid
        LEFT JOIN rework_old_variants v ON v.review_id=r.id
        WHERE r.decision='changes' ORDER BY r.id DESC""", (project,) if project is not None else ())


def picture_queues(rows, cards, reviews, saved, passes):
    """Follow rejected pictures through replacements, including members shared when copied."""
    by_id = {r["id"]:r for r in reviews}
    history = defaultdict(lambda: defaultdict(dict))
    for opinion in reviews:
        aid = opinion["asset"]
        if aid not in rows:
            continue
        old = opinion["old_variant"]
        if rows[aid]["version"] == opinion["version"]:
            old = rows[aid]["adopted"]["id"]
        if old:
            history[aid][old][opinion["id"]] = opinion
    for member in saved:
        aid, old = member["asset"], member["old_variant"]
        for note_id in json.loads(member["notes"]):
            if note_id in by_id:
                history[aid][old].setdefault(note_id,by_id[note_id])

    changes, rechecks = [], []
    for key in cards.order:
        pictures = defaultdict(list)
        for row in cards.groups[key]:
            if row["adopted"]:
                pictures[cards.pictures[row["id"]]].append(row)
        for number, (pic, members) in enumerate(pictures.items(), 1):
            relevant = []
            accepted = False
            for member in members:
                aid = member["id"]
                accepted |= (aid,member["version"]) in passes
                versions = history.get(aid)
                if versions:
                    current = member["adopted"]["id"]
                    baseline = current if current in versions else max(versions,key=lambda v:max(versions[v]))
                    relevant.append((baseline == current, member, versions[baseline]))
            if not relevant:
                continue
            # A current rejection wins over another reviewer's pass. A pass on this
            # shared new picture closes rechecks for all its cross-episode uses.
            current_rejections = [entry for entry in relevant if entry[0]]
            if accepted:
                exact = [r for _,m,notes in current_rejections for r in notes.values()
                         if r["asset"] == m["id"] and r["version"] == m["version"]]
                if not exact:
                    continue
            chosen = current_rejections or relevant
            feedback = {i:r for _,_,notes in chosen for i,r in notes.items()}
            original = feedback[max(feedback)]["origin_asset"]
            row = next((m for _,m,_ in chosen if m["id"]==original),chosen[0][1])
            items = changes if current_rejections else rechecks
            episodes = sorted({r["episode"] for r in members if r["episode"] is not None})
            episode_text = "第 " + "、".join(map(str, episodes)) + " 集" if episodes else "未标集数"
            items.append(dict(name=cards.names[key], row=row, number=number, members=members,
                              episodes=episode_text, feedback=[feedback[i] for i in sorted(feedback,reverse=True)]))
    return changes, rechecks


def handoff(project, title, items, kinds):
    count = sum(len(item["feedback"]) for item in items)
    intro = (f"请按最新版 SKILL.md 重绘《{title}》以下 {len(items)} 张替换图，共 {count} 条修改意见。"
             "开始前核对项目和图片版本。")
    if any(item["row"]["kind"] == "character" for item in items):
        intro += "同一角色的不同换装沿用同一张新脸。"
    lines = [intro, f"项目 ID：{project}"]
    for index, item in enumerate(items, 1):
        row = item["row"]
        lines.extend(("", f"{index}. {item['name']} · {kinds.get(row['kind'], row['kind'])}"
                      f" · 图 {item['number']} · {item['episodes']}"))
        for opinion in item["feedback"]:
            lines.append(f"  {opinion['reviewer'] or '审核员'}：{opinion['note']}")
        lines.append("  对应资产（同图跨集复用）："
                     if len(item["members"]) > 1 else "  对应资产：")
        for member in item["members"]:
            lines.append(f"    assetId={member['id']}  variantId={member['adopted']['id']}"
                         f"  reviewVersion={member['version']}")
    return "\n".join(lines)
