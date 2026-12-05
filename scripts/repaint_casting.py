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


def confirmed_face_path(faces, person):
    return faces / "confirmed-faces" / (art.digest_record(person) + ".json")


def ensemble_portraits(faces, snapshot, people):
    """Resolve the project's registered faces for named people actually in this shot."""
    if not people:
        return {}
    cast = art.read_record(faces / "cast.json")
    if (cast.get("environment"), cast.get("projectId")) != (snapshot["environment"], snapshot["projectId"]):
        raise ValueError("群像定脸的人物表与本项目不一致")
    choices = decisions(faces)
    result = {}
    for person in people:
        fixed = confirmed_face_path(faces, person)
        if fixed.is_file():
            ref = art.read_record(fixed)
            if ref.get("personId") != person or cast["assetPersonIds"].get(ref.get("assetId")) != person:
                raise ValueError(f"{person} 的已定参考与本剧人物表不符")
            _, file = confirmed_reference(faces, [ref], ref["assetId"], pin=False)
        else:
            name = (cast.get("portraits") or {}).get(person)
            if not name or Path(name).is_absolute():
                raise ValueError(f"请先登记本剧 {person} 已验收的正脸")
            file = (faces / name).resolve()
            if not file.is_relative_to(faces.resolve()) or not file.is_file():
                raise ValueError(f"{person} 的已定脸文件缺失或超出本项目")
        digest = hashlib.sha256(file.read_bytes()).hexdigest()
        choice = choices.get(person)
        if not fixed.is_file() and choice and choice.get("portraitSha256") != digest:
            raise ValueError(f"{person} 的定脸与首套验收记录不一致")
        result[person] = {"file": str(file), "sha256": digest}
    return result


def confirmed_sources(queue, project, snapshot, task, faces, *, rows=None):
    """Find already approved faces outside the active manifest, including aliases."""
    if snapshot.get("lookReviewVersion") != 2 or not task.get("runId"):
        return []
    cast = art.read_record(faces / "cast.json")
    if (cast.get("environment"), cast.get("projectId")) != (queue.environment, project):
        raise ValueError("人物表与当前项目不符")
    mapping = cast["assetPersonIds"]
    people = {mapping.get(m["assetId"]) for m in snapshot["members"]}
    if len(people) != 1 or not all(people):
        raise ValueError("先在全剧人物表核对本组成员及别名")
    person = people.pop()
    in_run = {a for i in task["items"] for a in art.member_ids(i["memberIds"])}
    path = confirmed_face_path(faces, person)
    fixed = art.read_record(path) if path.is_file() else None
    if fixed and (fixed["personId"] != person or mapping.get(fixed["assetId"]) != person):
        raise ValueError("已定脸的资产与本剧人物表不一致，请核对人物归属")
    if fixed and fixed["assetId"] in in_run:
        return [fixed]
    refs, unmapped = [], []
    if rows is None:
        rows = queue.assets(project, categories=("character",))["items"]
    for row in rows:
        primary = row.get("primaryImage") or {}
        if (row["assetId"] in in_run or row.get("repaintState") != "confirmed" or not human({"members": [row]})
                or art.ensemble.applies([row]) or not primary.get("variantId")
                or primary["variantId"] == (row.get("sourceImage") or {}).get("variantId")):
            continue
        owner = mapping.get(row["assetId"])
        if not owner:
            unmapped.append(row["assetId"])
        elif owner == person:
            refs.append({"assetId": row["assetId"], "variantId": primary["variantId"], "personId": person,
                         "episodeNumber": row.get("episodeNumber"), "url": primary.get("bucketUrl") or primary.get("url")})
    if fixed:
        if not any((r["assetId"], r["variantId"]) == (fixed["assetId"], fixed["variantId"]) for r in refs):
            raise ValueError("已定参考脸的来源主图发生变化，请核对原版本与现版本的人物一致性")
        return [fixed]
    if unmapped:
        raise ValueError("请执行窗口先用全剧角色清单、剧情和原帧补齐已确认角色的人物归属：" + "、".join(sorted(unmapped)))
    return sorted(refs, key=lambda r: (int(r["episodeNumber"]) if str(r["episodeNumber"]).isdecimal() else float("inf"), r["assetId"]))[:1]


def confirmed_reference(faces, refs, selected, *, variant=None, crop=None, pin=True):
    if selected is None and len(refs) == 1:
        selected = refs[0]["assetId"]
    source = next((r for r in refs if r["assetId"] == selected), None)
    if not source:
        raise ValueError("同一人物必须沿用本剧已定参考脸。允许的来源资产：" +
                         "、".join(r["assetId"] for r in refs))
    if variant is not None and source["variantId"] != variant:
        raise ValueError("已确认的来源主图版本已变化")
    if source.get("sourceSha256"):
        if crop is not None and crop != source.get("faceCrop"):
            raise ValueError("同一人物继续使用已定正脸及其原裁区")
        digest = source.get("portraitSha256", source["sourceSha256"])
        return source, reference(faces, {"sourceSha256": digest, "suffix": source["referenceSuffix"]})
    if not source.get("url"):
        raise ValueError("已确认主图暂缺可读取的地址，请重新读取本项目素材")
    root = faces / "references"
    root.mkdir(parents=True, exist_ok=True)
    from PIL import Image
    with tempfile.NamedTemporaryFile(dir=root, delete=False) as stream:
        tmp = Path(stream.name)
    try:
        with tmp.open("wb") as output:
            digest = art.media_digest(source["url"], output=output)
        with Image.open(tmp) as img:
            extension = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}.get(img.format)
            if not extension:
                raise ValueError("已确认的人物主图需要 PNG、JPEG 或 WebP")
            img.verify()
        dest = root / (digest + extension)
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)
    binding = {k: v for k, v in source.items() if k != "url"}
    if crop is not None:
        with Image.open(dest) as img:
            left, top, right, bottom = crop
            if not (0 <= left < right <= img.width and 0 <= top < bottom <= img.height):
                raise ValueError("正脸裁区超出来源主图")
            picture = io.BytesIO()
            img.crop(tuple(crop)).save(picture, format="PNG")
        data = picture.getvalue()
        portrait_digest = hashlib.sha256(data).hexdigest()
        with tempfile.NamedTemporaryFile(dir=root, delete=False) as out:
            temp = Path(out.name)
            out.write(data)
        dest = root / (portrait_digest + ".png")
        try:
            temp.replace(dest)
        finally:
            temp.unlink(missing_ok=True)
        binding.update(faceCrop=list(crop), portraitSha256=portrait_digest)
    binding.update(source="platform", sourceSha256=digest, referenceSuffix=dest.suffix)
    if pin:
        path = confirmed_face_path(faces, source["personId"])
        with (faces / "casting.lock").open("a+") as lock:
            art.acquire(lock)
            if path.is_file() and art.read_record(path) != binding:
                raise ValueError("该人物已固定参考脸，请回读原定脸继续")
            if not path.is_file():
                art.write_record(path, binding)
    return binding, dest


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
        if not human({"members": [row]}) or (art.costume.uses_look_review(queue) and art.ensemble.applies([row])):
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
        selected = (generation or {}).get("castingSelection") or {}
        if selected.get("source") == "platform":
            cast = art.read_record(faces / "cast.json")
            person = selected["personId"]
            if ((cast.get("projectId"), cast.get("environment")) != (snapshot["projectId"], snapshot["environment"])
                    or any(cast["assetPersonIds"].get(m["assetId"]) != person for m in snapshot["members"])
                    or review.get("personId") != person or review.get("sourceSha256") != selected["sourceSha256"]
                    or generation.get("faceReferenceSha256") != selected.get("portraitSha256", selected["sourceSha256"])):
                raise ValueError("须对照本组引用的平台已确认主图验收，并记录同一 personId 和 sourceSha256")
            if "faceCrop" in selected:
                file = faces / "references" / (selected["portraitSha256"] + ".png")
                if (cast["assetPersonIds"].get(selected["assetId"]) != person
                        or review.get("portraitSha256") != selected["portraitSha256"]
                        or hashlib.sha256(file.read_bytes()).hexdigest() != selected["portraitSha256"]):
                    raise ValueError("须对照同一人物已确认主图中的登记正脸裁区")
            return
        person, choice, portrait = casting_state(faces, snapshot)
        if generation is not None and generation.get("castingSelection") != selection(person, choice):
            raise ValueError("本次生成与当前选角决定不一致，请使用当前选角重新出图")
        if person != review["personId"] or not portrait or hashlib.sha256(portrait.read_bytes()).hexdigest() != review["portraitSha256"]:
            raise ValueError("人物或已验收正脸发生变化")
        if snapshot.get("individualMarketReview") and generation is not None:
            if choice and choice.get("portraitSha256"):
                first = choice.get("firstGenerationId")
                same_first = (first == review["generationId"] if first else choice["firstMembers"] == art.member_ids(snapshot["members"]))
                if not same_first and generation.get("faceReferenceSha256") != choice["portraitSha256"]:
                    raise ValueError("换装和重绘须使用该人物首次验收的新正脸作为图像输入")
            elif choice and choice.get("marketCasting") != art.individual_market.check_casting(snapshot, generation["costumeReview"]["marketLook"]):
                raise ValueError("选角依据已变化，请按当前派单与选角重新出图")
            if pin and not choice:
                choice = {"source": "project", "firstMembers": art.member_ids(snapshot["members"])}
        if not choice:
            return
        if choice["source"] == "library":
            if review.get("sourceSha256") != choice["sourceSha256"]:
                raise ValueError("正脸验收须核对所选库图并记录 sourceSha256")
            reference(faces, choice)
        if pin and not choice.get("portraitSha256"):
            data = decisions(faces)
            data[person] = {**choice, "portraitSha256": review["portraitSha256"]}
            if snapshot.get("individualMarketReview"):
                data[person]["firstGenerationId"] = review["generationId"]
            art.write_record(faces / "casting.json", data)


def context(queue, project, input_id):
    if queue.environment != "test" and getattr(queue, "assigned_artwork_version", None) != 2:
        raise ValueError("素材库需要测试环境或已启用选角的正式派单")
    art.check_access(queue, project)
    plan, groups = art.verified_plan(queue, project)
    snapshot = art.load_input(queue, project, input_id)
    look_file = art.artwork_folder(queue, project) / "prompts" / input_id / "look-review.json"
    if snapshot.get("lookReviewVersion") == 2:
        pinned = art.read_record(look_file) if look_file.is_file() else {}
        collective = (art.ensemble.subject(snapshot["members"], pinned) or {}).get("subjectKind") == "group"
    else:
        collective = queue.environment == "test" and art.ensemble.applies(snapshot["members"])
    if collective:
        raise ValueError("群像以整组同框造型核验")
    if not human(snapshot) or art.member_ids(snapshot["members"]) not in groups:
        raise ValueError("选角需要当前已核验的人形造型组")
    detail = queue.request("/projects/" + project)
    art.validate_input(queue, project, snapshot, detail, brief=art.preparation_brief(queue, project, detail, plan))
    faces = art.artwork_folder(queue, project) / "faces"
    task = detail.get("repaintTask") or {}
    refs = confirmed_sources(queue, project, snapshot, task, faces)
    if refs:
        raise ValueError("本人物已有确认主图，直接运行 group-prompt 沿用定脸，可选来源：" +
                         "、".join(r["assetId"] for r in refs))
    refresh_minor_inventory(queue, project, faces, task, members=snapshot["members"])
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
    result = {"personId": person}
    if snapshot.get("individualMarketReview"):
        result["marketContext"] = art.individual_market.context(snapshot)
    bound = decisions(faces).get(person)
    if bound and bound.get("portraitSha256"):
        _, _, portrait = casting_state(faces, snapshot)
        return {**result, "choice": bound, "referenceImage": str(portrait)}
    if bound and category is None and not refresh:
        selected = reference(faces, bound) if bound["source"] == "library" else None
        return {**result, "choice": bound, "referenceImage": str(selected) if selected else None}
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
    result.update(catalogId=version, categories=categories, pageSize=PAGE_SIZE)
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


def choose(queue, project, input_id, *, key, categories, reason, catalog_id, market=None):
    faces, snapshot, person = context(queue, project, input_id)
    casting_plan = art.individual_market.check_casting(snapshot, market) if snapshot.get("individualMarketReview") else None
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
    if casting_plan:
        choice["marketCasting"] = casting_plan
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
