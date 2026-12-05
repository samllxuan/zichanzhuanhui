"""Test-project casting decisions shared by all costume groups of one person."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import hashlib
import io
import math
import tempfile
from pathlib import Path

if __package__:
    from .repaint_cleanup import casting_cache_root, io_path, legacy_casting_cache_root
    from . import repaint_artwork as art
    from .repaint_face_library import FaceLibrary
else:
    from repaint_cleanup import casting_cache_root, io_path, legacy_casting_cache_root
    import repaint_artwork as art
    from repaint_face_library import FaceLibrary

PAGE_SIZE = 16


def human(snapshot):
    return any(m["type"] == "character" and (m.get("character") or {}).get("form")
               not in ("非人形态", "非人形", "动物", "动物形态", "动物形", "animal")
               for m in snapshot["members"])


def appearances(queue, project):
    if queue.environment != "test" and getattr(queue, "assigned_artwork_version", None) != 2:
        raise ValueError("素材库需要测试环境或已启用选角的正式派单")
    art.check_access(queue, project)
    faces = art.artwork_folder(queue, project) / "faces"
    cast = art.read_record(faces / "cast.json")
    if (cast.get("environment"), cast.get("projectId")) != (queue.environment, project):
        raise ValueError("人物表不属于当前项目或环境")
    people, unmapped = {}, []
    task = queue.detail(project)
    dispatched = {asset for item in task.get("items", []) for asset in art.member_ids(item["memberIds"])}
    for row in queue.assets(project, categories=("character",))["items"]:
        if not human({"members": [row]}) or (queue.environment == "test" and art.ensemble.applies([row])):
            continue
        person = cast["assetPersonIds"].get(row["assetId"])
        if not person:
            unmapped.append({"assetId": row["assetId"], "name": row.get("name"), "episodeNumber": row.get("episodeNumber")})
            continue
        entry = people.setdefault(person, {"names": set(), "episodes": set(), "members": [], "platformLead": False})
        entry["members"].append({"assetId": row["assetId"], "episodeNumber": row.get("episodeNumber"),
                                 "linkGroupId": row.get("linkGroupId"), "inDispatch": row["assetId"] in dispatched,
                                 "primaryVariantId": (row.get("primaryImage") or {}).get("variantId")})
        if row.get("name"):
            entry["names"].add(row["name"])
        episode = row.get("episodeId") or row.get("episodeNumber")
        if episode is not None:
            entry["episodes"].add(str(episode))
        if (row.get("character") or {}).get("leadRole") == "lead":
            entry["platformLead"] = True
    for person, entry in people.items():
        entry["names"] = sorted(entry["names"])
        entry["episodes"] = sorted(entry["episodes"])
        entry["episodeCount"] = len(entry["episodes"])
        entry["appearanceKey"] = art.digest_record([person, entry["episodes"], sorted(m["assetId"] for m in entry["members"])])
    result = {"projectId": project, "environment": queue.environment, "runId": task.get("runId"), "people": people, "unmapped": unmapped,
              "mappingDigest": art.digest_record(cast["assetPersonIds"])}
    art.write_record(faces / "appearances.json", result)
    return result


def refresh_minor_inventory(queue, project, faces, task, *, force=False, members=None):
    path = faces / "cast.json"
    if not path.is_file():
        return
    cast = art.read_record(path)
    roles = cast.get("castingRoles") or {}
    if "minor" not in roles.values() or (members is not None and not any(
            roles.get(cast["assetPersonIds"].get(m["assetId"])) == "minor" for m in members)):
        return
    path = faces / "appearances.json"
    try:
        saved = art.read_record(path) if path.is_file() and not force else {}
    except (ValueError, OSError):
        saved = {}
    if (saved.get("runId") != task.get("runId") or saved.get("mappingDigest") != art.digest_record(cast["assetPersonIds"])
            or any("appearanceKey" not in entry for entry in saved.get("people", {}).values())):
        appearances(queue, project)


def cast_info(faces, snapshot):
    cast = art.read_record(faces / "cast.json")
    if (cast.get("environment"), cast.get("projectId")) != (snapshot["environment"], snapshot["projectId"]):
        raise ValueError("人物表不属于当前项目或环境")
    people = {cast["assetPersonIds"].get(m["assetId"]) for m in snapshot["members"]}
    if len(people) != 1 or not all(isinstance(p, str) and p.strip() for p in people):
        raise ValueError("先按全剧人物表核对本组成员的 personId")
    person = people.pop()
    portrait = (cast.get("portraits") or {}).get(person)
    if portrait:
        path = (faces / portrait).resolve()
        if Path(portrait).is_absolute() or not path.is_relative_to(faces.resolve()) or not path.is_file():
            raise ValueError("本剧已登记的正脸文件缺失或超出项目")
        portrait = path
    role = cast.get("castingRoles", {}).get(person)
    if portrait and "castingRoles" not in cast and art.artwork_version(snapshot) == 1:
        return person, "existing", portrait
    counts = faces / "appearances.json"
    lead = any((m.get("character") or {}).get("leadRole") == "lead" for m in snapshot["members"])
    if counts.is_file():
        inventory = art.read_record(counts)
        if inventory["mappingDigest"] != art.digest_record(cast["assetPersonIds"]):
            raise ValueError("人物归属已变化，请重新运行 cast-inventory")
        entry = inventory["people"].get(person, {})
        lead = lead or entry.get("platformLead", False)
        if role == "minor" and entry.get("episodeCount", 0) > 1:
            review = (cast.get("minorRoleReviews") or {}).get(person) or {}
            if (not entry.get("appearanceKey") or review.get("appearanceKey") != entry["appearanceKey"]
                    or not isinstance(review.get("reason"), str) or not review["reason"].strip()):
                role = "recurring"
    if lead:
        role = "lead"
    if not decisions(faces).get(person):
        # A resumed production can add classification after its portraits were already approved.
        digest = hashlib.sha256(portrait.read_bytes()).hexdigest() if portrait else None
        prior = set()
        for path in (faces.parent / "approvals").glob("*.json"):
            old = art.read_record(path).get("faceReview") or {}
            if old.get("personId") == person and old.get("decision") == "approved" and old.get("portraitSha256"):
                prior.add(old["portraitSha256"])
        if prior:
            if digest not in prior:
                raise ValueError("已有人物正脸验收记录，请恢复已验收正脸后续跑")
            return person, "existing", portrait
        if portrait and "castingRoles" not in cast:
            return person, "existing", portrait
    if role not in ("lead", "recurring", "minor"):
        raise ValueError("先在 castingRoles 登记本剧人物定位 lead、recurring 或 minor")
    return person, role, portrait


def decisions(faces):
    file = faces / "casting.json"
    return art.read_record(file) if file.is_file() else {}


def reference(faces, choice):
    root = (faces / "references").resolve()
    file = (root / (choice["sourceSha256"] + choice["suffix"])).resolve()
    if file.parent != root or not file.is_file() or hashlib.sha256(file.read_bytes()).hexdigest() != choice["sourceSha256"]:
        raise ValueError("本剧已选库图缺失或摘要变化")
    return file


def casting_state(faces, snapshot):
    person, role, portrait = cast_info(faces, snapshot)
    choice = decisions(faces).get(person)
    if choice:
        if choice.get("portraitSha256"):
            if not portrait or hashlib.sha256(portrait.read_bytes()).hexdigest() != choice["portraitSha256"]:
                raise ValueError("登记正脸与本剧首次验收绑定不一致")
        elif choice["firstMembers"] != art.member_ids(snapshot["members"]):
            raise ValueError("请先完成该人物首套造型的正脸验收")
        return person, choice, portrait
    if role in ("lead", "recurring"):
        raise ValueError("该人物须先运行 face-options 和 face-choice 完成素材库选角")
    return person, None, portrait


def prompt_reference(faces, snapshot):
    _, choice, portrait = casting_state(faces, snapshot)
    return selected_reference(faces, choice, portrait)


def selected_reference(faces, choice, portrait):
    if choice and choice["source"] == "library" and not choice.get("portraitSha256"):
        return reference(faces, choice)
    return portrait if not choice or choice.get("portraitSha256") else None


def selection(person, choice):
    result = {"personId": person, "source": choice["source"] if choice else "project"}
    if choice and choice["source"] == "library":
        result.update({k: choice[k] for k in ("bucket", "key", "sourceSha256")})
    return result


def check_review(faces, snapshot, review, *, pin=False, generation=None):
    # Share the decision lock with candidate selection and concurrent first acceptance.
    with ((faces / "casting.lock").open("a+") if pin else nullcontext()) as lock:
        if pin:
            art.acquire(lock)
        person, choice, portrait = casting_state(faces, snapshot)
        if generation is not None and generation.get("castingSelection") != selection(person, choice):
            raise ValueError("本次生成与当前选角决定不一致，请使用当前选角重新出图")
        if person != review["personId"] or not portrait or hashlib.sha256(portrait.read_bytes()).hexdigest() != review["portraitSha256"]:
            raise ValueError("人物或已验收正脸发生变化")
        if not choice:
            return
        if choice["source"] == "library":
            if review.get("sourceSha256") != choice["sourceSha256"]:
                raise ValueError("正脸验收须核对所选库图并记录 sourceSha256")
            reference(faces, choice)
        if pin and not choice.get("portraitSha256"):
            data = decisions(faces)
            data[person]["portraitSha256"] = review["portraitSha256"]
            art.write_record(faces / "casting.json", data)


def context(queue, project, input_id):
    if queue.environment != "test" and getattr(queue, "assigned_artwork_version", None) != 2:
        raise ValueError("素材库需要测试环境或已启用选角的正式派单")
    art.check_access(queue, project)
    plan, groups = art.verified_plan(queue, project)
    snapshot = art.load_input(queue, project, input_id)
    if queue.environment == "test" and art.ensemble.applies(snapshot["members"]):
        raise ValueError("群像以整组同框造型核验")
    if not human(snapshot) or art.member_ids(snapshot["members"]) not in groups:
        raise ValueError("选角需要当前已核验的人形造型组")
    detail = queue.request("/projects/" + project)
    art.validate_input(queue, project, snapshot, detail, brief=art.preparation_brief(queue, project, detail, plan))
    faces = art.artwork_folder(queue, project) / "faces"
    refresh_minor_inventory(queue, project, faces, detail.get("repaintTask") or {}, members=snapshot["members"])
    person, role, _ = cast_info(faces, snapshot)
    if role not in ("lead", "recurring"):
        raise ValueError("此人物沿用已定正脸或普通配角流程")
    return faces, snapshot, person


def catalog_file(cache, person):
    return cache / "indexes" / (art.digest_record(person) + ".json")


def page_file(cache, person, version, category, number):
    return cache / "pages" / (art.digest_record([person, version, category, number]) + ".json")


def existing_catalog(cache, legacy, person):
    current = io_path(catalog_file(cache, person))
    previous = io_path(legacy / "index.json")
    return previous if not current.is_file() and previous.is_file() else current


def options(queue, project, input_id, *, category=None, page=1, refresh=False):
    faces, snapshot, person = context(queue, project, input_id)
    bound = decisions(faces).get(person)
    if bound and bound.get("portraitSha256"):
        _, _, portrait = casting_state(faces, snapshot)
        return {"personId": person, "choice": bound, "referenceImage": str(portrait)}
    if bound and category is None and not refresh:
        selected = reference(faces, bound) if bound["source"] == "library" else None
        return {"personId": person, "choice": bound, "referenceImage": str(selected) if selected else None}
    lib = FaceLibrary(queue.runs_dir / "七牛素材库配置.env")
    cache_root = casting_cache_root(faces, snapshot.get("artworkScope"))
    legacy = legacy_casting_cache_root(faces, snapshot.get("artworkScope")) / "searches" / art.digest_record(person)
    index = existing_catalog(cache_root, legacy, person)
    if refresh or not index.is_file():
        catalog = lib.catalog()
        art.write_record(catalog_file(cache_root, person), catalog)
    else:
        catalog = art.read_record(index)
    if (catalog["bucket"], catalog["prefix"]) != (lib.bucket, lib.prefix):
        raise ValueError("素材库配置已变，请使用 --refresh")
    objects = catalog["objects"]
    version = art.digest_record(catalog)
    categories = {}
    for entry in objects.values():
        name = entry["category"]
        categories[name] = categories.get(name, 0) + 1
    result = {"personId": person, "catalogId": version, "categories": categories, "pageSize": PAGE_SIZE}
    if category is None:
        return result
    keys = sorted(k for k, v in objects.items() if v["category"] == category)
    pages = math.ceil(len(keys) / PAGE_SIZE)
    if not 1 <= page <= pages:
        raise ValueError("候选目录或页码不存在")
    keys = keys[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]
    cache = cache_root / "library-cache"
    with ThreadPoolExecutor(max_workers=4) as pool:
        files = list(pool.map(lambda k: lib.fetch(k, objects[k], cache), keys))
    from PIL import Image, ImageDraw, ImageOps

    sheet = Image.new("RGB", (4 * 192, math.ceil(len(keys) / 4) * 212), "white")
    draw = ImageDraw.Draw(sheet)
    for i, file in enumerate(files):
        with Image.open(file) as image:
            tile = ImageOps.exif_transpose(image).convert("RGB")
            tile.thumbnail((190, 188))
            x, y = (i % 4) * 192, (i // 4) * 212
            sheet.paste(tile, (x + (192 - tile.width) // 2, y))
            draw.text((x + 5, y + 189), str(i + 1), fill="black")
    page_record = page_file(cache_root, person, version, category, page)
    dest = page_record.parent
    dest.mkdir(parents=True, exist_ok=True)
    sheet_path = page_record.with_suffix(".jpg")
    with tempfile.NamedTemporaryFile(dir=dest, delete=False) as f:
        tmp = Path(f.name)
    try:
        sheet.save(tmp, format="JPEG")
        tmp.replace(sheet_path)
    finally:
        tmp.unlink(missing_ok=True)
    art.write_record(page_record, {"keys": keys})
    return {**result, "pages": pages, "page": page, "sheet": str(sheet_path),
            "candidates": [{"number": i, "key": k, "file": str(f)} for i, (k, f) in enumerate(zip(keys, files), 1)]}


def choose(queue, project, input_id, *, key, categories, reason, catalog_id):
    faces, snapshot, person = context(queue, project, input_id)
    if not reason.strip():
        raise ValueError("请记录基于候选原图和剧情的选角依据")
    cache_root = casting_cache_root(faces, snapshot.get("artworkScope"))
    legacy = legacy_casting_cache_root(faces, snapshot.get("artworkScope")) / "searches" / art.digest_record(person)
    index = existing_catalog(cache_root, legacy, person)
    catalog = art.read_record(index)
    if catalog_id != art.digest_record(catalog):
        raise ValueError("候选目录版本已变化，请重新查看")
    lib = FaceLibrary(queue.runs_dir / "七牛素材库配置.env")
    if (catalog["bucket"], catalog["prefix"]) != (lib.bucket, lib.prefix):
        raise ValueError("素材库配置已变，请刷新候选")
    objects = catalog["objects"]
    def reviewed_keys(category):
        keys = sorted(k for k, obj in objects.items() if obj["category"] == category)
        seen = set()
        for offset in range(0, len(keys), PAGE_SIZE):
            number = offset // PAGE_SIZE + 1
            path = io_path(page_file(cache_root, person, catalog_id, category, number))
            if not path.is_file():
                path = io_path(legacy / catalog_id / art.digest_record(category) / f"{number}.json")
            if path.is_file() and art.read_record(path)["keys"] == keys[offset:offset + PAGE_SIZE]:
                seen.update(keys[offset:offset + PAGE_SIZE])
        return seen

    choice = {"source": "generated", "catalogId": catalog_id, "reason": reason.strip(),
              "firstMembers": art.member_ids(snapshot["members"])}
    if key is not None:
        entry = objects.get(key)
        if not entry or key not in reviewed_keys(entry["category"]):
            raise ValueError("先查看包含该库图的候选页")
        data = lib.fetch(key, entry, cache_root / "library-cache").read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        from PIL import Image
        with Image.open(io.BytesIO(data)) as image:
            suffix = "." + ("jpg" if image.format == "JPEG" else image.format.lower())
        choice.update(source="library", bucket=lib.bucket, key=key, etag=entry["etag"], sourceSha256=digest, suffix=suffix)
    else:
        if objects and not categories:
            raise ValueError("未找到合适库图时须列明已目视核对的适用目录")
        for category in categories:
            keys = {k for k, v in objects.items() if v["category"] == category}
            seen = reviewed_keys(category)
            if not keys or keys != seen:
                raise ValueError("适用目录尚未完整查看，请补看候选页")
        choice["reviewedCategories"] = sorted(set(categories))
    with (faces / "casting.lock").open("a+") as lock:
        art.acquire(lock)
        all_choices = decisions(faces)
        old = all_choices.get(person)
        if old and old["firstMembers"] != choice["firstMembers"] and not old.get("portraitSha256"):
            _, groups = art.verified_plan(queue, project)
            if old["firstMembers"] in groups:
                raise ValueError("另一造型正在为该人物定脸，请先完成首套验收")
        if old and old.get("portraitSha256"):
            if (old["source"], old.get("key"), old.get("sourceSha256")) == (choice["source"], key, choice.get("sourceSha256")):
                return old
            raise ValueError("本剧人物已验收定脸，须沿用已绑定的正脸")
        if key is not None:
            if any(p != person and (c.get("sourceSha256") == digest or (c.get("bucket"), c.get("key")) == (lib.bucket, key))
                   for p, c in all_choices.items()):
                raise ValueError("同一库图已由本剧其他人物使用")
            folder = faces / "references"
            folder.mkdir(exist_ok=True)
            file = folder / (digest + suffix)
            if not file.exists() or hashlib.sha256(file.read_bytes()).hexdigest() != digest:
                with tempfile.NamedTemporaryFile(dir=folder, delete=False) as f:
                    tmp = Path(f.name)
                try:
                    tmp.write_bytes(data)
                    tmp.replace(file)
                finally:
                    tmp.unlink(missing_ok=True)
        all_choices[person] = choice
        art.write_record(faces / "casting.json", all_choices)
    return choice
