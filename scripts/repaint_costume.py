"""Validate the execution window's wardrobe comparison before issuing a prompt."""
import hashlib
import json
import re

if __package__:
    from .repaint_cleanup import io_path, read_record
    from .repaint_delivery import media_digest, source_version, write_record
    from .repaint_lock import acquire
else:
    from repaint_cleanup import io_path, read_record
    from repaint_delivery import media_digest, source_version, write_record
    from repaint_lock import acquire

# Compare shape and construction at the same framing, independently of colour or trim.
STRUCTURE = {
    "主衣件": "连身裙 分体裙装 连体裤 分体裤装 长袍 外套 上衣 背心 披搭 围裹 无上衣",
    "叠穿": "单层 内外两层 三层及以上",
    "肩部": "双肩覆盖 单肩搭落 露肩 合肩 落肩 宽肩",
    "廓形": "直筒 收腰 宽摆 茧形 箱形 贴身 宽松",
    "开合": "套头 对襟 斜襟 交叠 敞开 侧开 后开",
    "领型": "无领 立领 翻领 驳领 披领 连帽",
    "衣长": "腰上 齐腰 及胯 及膝 过膝 及踝",
}


def uses_look_review(queue):
    return queue.environment == "test" or getattr(queue, "assigned_look_review_version", 1) == 2


def project_palette(queue, project, *, initialize=False):
    """Pin the project's first wardrobe policy across preparations and runs."""
    if initialize and not uses_look_review(queue):
        return None
    rounds = queue.workdir(project)
    prep = rounds.parent / "pre-dispatch"
    path = prep / "palette-policy.json"
    if not path.is_file():
        if not initialize:
            return None  # Old snapshots remain byte-for-byte reproducible.
        prep.mkdir(parents=True, exist_ok=True)
        with (prep / "palette-policy.lock").open("a+b") as lock:
            acquire(lock)
            if not path.is_file():
                # The scheduler can reserve a window before the first claim. Count
                # actual preparation or execution, independently of the run ID.
                previous = any((prep / name).exists() for name in (
                    "intake-scope.json", "latest.json", "pending-links.json", "artwork/worklist.json", "artwork/faces/cast.json"))
                if not previous:
                    previous = any(next(rounds.glob("*/" + name), None) is not None for name in (
                        "claim.json", "started", "start-receipt.json", "pre-dispatch-links.json", "upload-acks"))
                policy = "original" if previous else "redesign"
                write_record(path, {"environment": queue.environment, "projectId": project, "policy": policy})
    record = read_record(path)
    if (record.get("projectId") != project or record.get("environment") != queue.environment
            or record.get("policy") not in ("original", "redesign")):
        raise ValueError("配色规则与当前环境或项目档案不符")
    return record["policy"]


def check_frame_source(queue, project, run, member, url, frame, fingerprint, candidate_id):
    asset = member["assetId"]
    version = member.get("sourceVariantId")
    if candidate_id is not None:
        candidates = queue.candidate_frames(project, asset)
        if version and candidates["sourceImageVariantId"] != version:
            raise ValueError("候选帧已更换原图版本，请重新取材")
        matches = [c for c in candidates["frames"] if c.get("frameId") == candidate_id and c.get("url")]
        if not candidate_id or len(matches) != 1 or media_digest(matches[0]["url"]) != fingerprint:
            raise ValueError("服饰检查图片与本成员的候选帧不符")
        return
    if run:
        directory = queue.workdir(project, run) / "video-review" / hashlib.sha256(asset.encode()).hexdigest()
        if frame.parent in ((directory / kind).resolve() for kind in ("nearby", "episode")):
            index = frame.parent / "frames.json"
            proof = read_record(index) if index.is_file() else {}
            same_source = (proof.get("sourceVariantId") == version if version
                           else url and proof.get("sourceKey") == source_version({"url": url}))
            if ((proof.get("environment"), proof.get("projectId"), proof.get("runId"), proof.get("assetId"))
                    == (queue.environment, project, run, asset) and same_source
                    and proof.get("frames", {}).get(frame.name) == fingerprint):
                return
            raise ValueError("邻镜取材记录或图片已变化，请重新运行 review-video")
    if not url:
        raise ValueError("本成员没有可核对的平台原图")
    if version and not version.startswith("url-sha256:"):
        identity = [queue.environment, project, asset, version]
        key = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
        path = io_path(queue.workdir(project).parent / "pre-dispatch" / "frame-digests" / (key + ".json"))
        try:
            saved = read_record(path) if path.is_file() else {}
        except (ValueError, OSError):
            saved = {}  # A disposable digest cache can be rebuilt from the platform.
        expected = saved.get("sha256") if saved.get("source") == identity else None
        if not isinstance(expected, str) or not re.fullmatch("[0-9a-f]{64}", expected):
            expected = media_digest(url)
            write_record(path, {"source": identity, "sha256": expected})
    else:
        expected = media_digest(url)
    if expected != fingerprint:
        raise ValueError("服饰检查图片与本成员的平台原图不符，请核对取材或使用已查证的邻镜")


def check_costume(review, queue, project, scope, members, brief, sources, run):
    project_dir = queue.workdir(project).parent
    if not isinstance(review, dict):
        raise ValueError("人形角色出图前须提供 --costume-review，先核对本组原片与服饰设计")
    if (review.get("projectId") != project_dir.name or review.get("scopeId") != scope
            or review.get("assetId") not in {member["assetId"] for member in members}):
        raise ValueError("服饰检查与当前项目、取材编号或所选参考成员不符")

    def required(field):
        value = review.get(field)
        if not isinstance(value, str) or not value.strip() or value.strip().startswith("<"):
            raise ValueError(f"服饰检查缺少 {field}")
        return value.strip()

    source = required("source")
    required("evidence")
    constraints = required("constraints")
    outfit = required("outfit")
    record = dict(review)
    comparison_fields = ("axis", "before", "after", "visibleDifference")
    lines = ["本组服饰设计", f"剧情与穿戴约束：{constraints}", f"成图穿搭：{outfit}"]
    if source == "description":
        required("lookupResult")
        if any(review.get(key) for key in ("frameFile", "frameSha256", "originalOutfit", *comparison_fields)):
            raise ValueError("文字原创须说明查证结果，不能登记未经确认的原帧差异")
        lines.append("可用画面未能确认本套服饰，按资产文字和剧情设计可见穿搭。")
    elif source == "frame":
        original = required("originalOutfit")
        frame = (project_dir / required("frameFile")).resolve()
        if not frame.is_relative_to(project_dir.resolve()) or not frame.is_file():
            raise ValueError("服饰检查需要本项目内实际查看的原帧图片")
        from PIL import Image
        with frame.open("rb") as stream:
            with Image.open(stream) as img:
                img.verify()
            stream.seek(0)
            digest = hashlib.sha256()
            for block in iter(lambda: stream.read(65536), b""):
                digest.update(block)
        fingerprint = digest.hexdigest()
        if review.get("frameSha256", fingerprint) != fingerprint:
            raise ValueError("服饰检查的原帧已变更，请重新核对")
        record.update(frameFile=str(frame.relative_to(project_dir.resolve())), frameSha256=fingerprint)
        asset = review["assetId"]
        member = next(m for m in members if m["assetId"] == asset)
        check_frame_source(queue, project, run, member, sources[asset], frame, fingerprint, review.get("candidateFrameId"))
        if brief.get("costumeLocalization") == "keep":
            if any(review.get(key) for key in comparison_fields):
                raise ValueError("项目指定保留服饰，请核实当前穿搭并移除结构改动")
            lines.append(f"本场须保留的可见原穿搭：{original}")
        else:
            axis = required("axis")
            before, after = required("before"), required("after")
            choices = STRUCTURE.get(axis, "").split()
            if before not in choices or after not in choices or before == after or original == outfit:
                raise ValueError("服饰差异须是原帧可见部位的结构变化。请按运行说明填写 axis、before、after")
            visible = required("visibleDifference")
            lines.extend([f"新造型的{axis}：{after}", f"同一景别可见的设计：{visible}"])
    else:
        raise ValueError("服饰检查 source 须为 frame 或 description")
    if brief.get("costumeLocalization") == "keep":
        lines.append("按项目要求保留已能确认的原片服饰与穿戴状态。")
    return "\n".join(lines), record


# Category is adjudicated for this look by the project window. These terms catch
# explicit contradictions between that decision and instructions/visible evidence.
PATTERNS = {
    "dress": r"礼裙|连衣裙|连身裙|裙装|长裙|短裙|裙身|裙摆|裙裾|\b(?:dress(?:es)?|gowns?|skirts?)\b",
    "trousers": r"裤(?:子|装|腿|管|脚|型|裆)|长裤|短裤|西裤|阔裤|连体裤|阔腿裤|牛仔裤|两条独立的腿筒|\b(?:trousers?|pants|jumpsuits?|pantaloons?|culottes)\b",
    "robe": r"长袍|道袍|袍摆|\brobes?\b",
}
HISTORY = re.compile(r"^(?:旧稿|上次|历史记录|退回原因|前稿|上一稿)(?:曾|误|画|穿|为|是|[：:])")


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def requirement_for(row, members):
    rule = row.get("costumeRequirement")
    if "costumeRequirement" not in row:
        return None
    if not isinstance(rule, dict) or not all(nonempty(rule.get(k)) for k in ("category", "purpose", "editable")):
        raise ValueError("本套造型须登记品类、剧情用途和可改部分，自由设计用 free")
    evidence = rule.get("memberEvidence")
    if not isinstance(evidence, dict) or set(evidence) != set(members) or not all(map(nonempty, evidence.values())):
        raise ValueError("须逐成员核对本组原帧、描述与剧情，记录锁定或自由设计的依据")
    keep = rule.get("mustKeep")
    if not isinstance(keep, list) or not all(map(nonempty, keep)):
        raise ValueError("mustKeep 须列出本套有依据的造型约束")
    pieces = rule.get("requiredPieces", {})
    if not isinstance(pieces, dict) or pieces.keys() - GARMENT_SLOT.keys() or not all(map(nonempty, pieces.values())):
        raise ValueError("必留衣件须以服装部位和具体衣件登记")
    return rule


def requirements(plan):
    if plan.get("environment") != "test" and plan.get("lookReviewVersion") != 2:
        return []
    return sorted((sorted(g["assetIds"]), requirement_for(g, g["assetIds"])) for g in plan["groups"]
                  if "costumeRequirement" in g)


def separate_history(text):
    active, history = [], []
    for line in text.splitlines():
        for part in re.split(r"(?<=[。！？；;])", line):
            part = part.strip()
            if not part:
                continue
            if HISTORY.match(part):
                if re.search(r"[，,]|换成|改为|这次|本次|请|要求|展现|重新|改成|画出", part):
                    raise ValueError("请将退回原因与当前生成要求分开记录")
                history.append(part)
            else:
                active.append(part)
    return "\n".join(active), history


def categories(text):
    # Negatives describe absences only within their own clause.
    found = set()
    text = re.sub(r"\bdress(?=[ -](?:code|pants|trousers|shoes|shirt)\b)", "", text, flags=re.I)
    for phrase in re.split(r"[，,。；;：:\n]", text):
        for name, pattern in PATTERNS.items():
            for m in re.finditer(pattern, phrase, re.I):
                if not re.search(r"(不要|避免|不画|不是|并非|不见|没有|看不到|无|without|no)\s*(?:独立|分开(?:的)?|明显|任何)?\s*$", phrase[:m.start()], re.I):
                    found.add(name)
    return found


class CostumeMismatch(ValueError):
    """A stated design or visible garment conflicts with the reviewed look."""


def match_category(expected, declared, text):
    if not nonempty(declared):
        raise ValueError("请登记本次实际品类")
    declared = category_name(declared)
    if not compatible_category(category_name(expected), declared):
        raise CostumeMismatch(f"服饰品类不符：本套要求 {expected}，登记为 {declared}")
    found = primary_category(text)
    separates = re.search(r"半身裙|半裙|分体裙装|\b(?:separate|two-piece) skirt\b", text, re.I)
    if declared == "skirted" and found and found <= {"dress", "skirt", "skirted"}:
        found = {"skirted"}
    if declared in ("dress", "skirt") and found == {"skirted"}:
        found = {declared}
    if (declared == "dress" and separates) or ("trousers" in found and found.intersection({"dress", "skirt", "skirted"})):
        raise CostumeMismatch("服饰品类不符：出现分体裙装或互斥的裙装和裤装")
    if declared == "free":
        raise ValueError("自由设计也须登记本次实际选择的品类")
    known = {*PATTERNS, "skirt", "skirted", "旗袍"}
    if declared not in known and declared != "分层穿搭" and declared.casefold() not in text.casefold():
        raise ValueError("自定义服饰品类须在当前穿搭或实际画面观察中写明")
    if declared in known and found - {declared}:
        raise CostumeMismatch(f"服饰品类不符：登记为 {declared}，可辨认的衣件或结构为 {sorted(found)}")
    if declared in known and declared not in found and not (declared == "skirt" and "裙摆" in text):
        raise ValueError("请说明足以辨认本次品类的实际衣件或可见结构")


def cohort_outfits(review, rule):
    """Check each wardrobe within a group photograph against its own description."""
    entries = review.get("cohorts")
    if not isinstance(entries, dict) or len(entries) < 2:
        raise ValueError("群像有多套穿搭时请用 cohorts 分别记录各类成员与实际穿搭")
    parts = []
    for label, entry in entries.items():
        if not nonempty(label) or not isinstance(entry, dict) or not nonempty(entry.get("outfit")):
            raise ValueError("请按群像成员分别说明穿搭")
        match_category(rule["category"], entry.get("category"), entry["outfit"])
        parts.append(label + "：" + entry["outfit"])
    return "；".join(parts)


def current_design(design, review, rule, *, group_portrait=False):
    if not isinstance(review, dict) or not nonempty(review.get("outfit")):
        raise ValueError("需要本次服饰预检与一套当前穿搭")
    outfit = review["outfit"].strip()
    active, history = separate_history(design)
    if active == outfit:
        active = ""
    if categories(active) or re.search(r"披袖|领口|腰线|斜襟|袖口|吊带|上衣|西装|blouse|neckline|sleeve", active, re.I):
        raise ValueError("服饰品类或当前设计重复：把当前穿搭写入 outfit 一次，旧稿归入历史")
    if separate_history(outfit)[1]:
        raise ValueError("当前穿搭中包含历史要求")
    if group_portrait and "cohorts" in review:
        if outfit != cohort_outfits(review, rule):
            raise ValueError("群像当前穿搭须逐项对应 cohorts")
    else:
        match_category(rule["category"], review.get("designedCategory"), outfit)
    check_pieces(rule, outfit, review.get("pieces"))
    return active or "依照本套造型设计。", history


def validate_sent(prompt, rule, review, *, group_portrait=False):
    # Operate on the composed instructions, excluding quoted source metadata.
    _, boundary, directions = prompt.partition("\n本组转绘设计\n")
    outfits = [line.removeprefix("成图穿搭：") for line in directions.splitlines() if line.startswith("成图穿搭：")]
    if not boundary or outfits != [review["outfit"].strip()]:
        raise ValueError("最终提示词须只有一套当前穿搭")
    directions = "\n".join(line for line in directions.splitlines() if not line.startswith("人物面部参考图（"))
    if group_portrait and "cohorts" in review:
        entries = review["cohorts"]
        for phrase in re.split(r"[，,。；;\n]", directions.replace("成图穿搭：" + cohort_outfits(review, rule), "")):
            if primary_category(phrase):
                labelled = [entry for label, entry in entries.items() if label in phrase]
                for entry in labelled or entries.values():
                    match_category(rule["category"], entry["category"], entry["outfit"] + "。" + phrase)
    else:
        match_category(rule["category"], review["designedCategory"], directions)


def check_visible(rule, review, precheck, keep, *, group_portrait=False):
    visual = review.get("costumeVisual")
    views = ("ensemble",) if group_portrait else ("front", "side", "back")
    if not isinstance(visual, dict) or not all(nonempty(visual.get(k)) for k in views):
        if group_portrait:
            raise ValueError("打开群像 PNG，在 costumeVisual.ensemble 说明同框可见的实际穿搭")
        raise ValueError("打开本次 PNG，分别记录全身正、侧、背的可见结构")
    observation = "\n".join([visual[k] for k in views] + [review["costumeObservation"], review.get("observation", "")])
    if group_portrait and "cohorts" in precheck:
        observed = visual.get("cohorts")
        if not isinstance(observed, dict) or set(observed) != set(precheck["cohorts"]):
            raise ValueError("打开群像并逐项记录各类成员画面中可见的衣件")
        cohort_outfits(visual, rule)
        for label, entry in precheck["cohorts"].items():
            if not compatible_category(category_name(entry["category"]), category_name(observed[label]["category"])):
                raise CostumeMismatch("群像成员实际穿搭与本次设计不符")
    else:
        match_category(rule["category"], visual.get("category"), observation)
        if not compatible_category(category_name(precheck["designedCategory"]), category_name(visual["category"])):
            raise CostumeMismatch("实际 PNG 品类与本次设计不符")
    check_pieces(rule, observation, visual.get("pieces"))
    retained = visual.get("retained")
    if not isinstance(retained, dict) or set(retained) != set(rule["mustKeep"]) or not all(map(nonempty, retained.values())):
        raise ValueError("须逐项记录画面如何满足本组剧情约束")
    if keep and visual.get("sourceCostumePreserved") is not True:
        raise ValueError("保留原服须目视确认原有穿搭")
    if keep or precheck["source"] == "description":
        return
    if not nonempty(visual.get("axis")) or not nonempty(visual.get("observedShape")):
        raise ValueError("请记录同角度可见的结构轴及形态")
    if (visual["axis"], visual["observedShape"]) != (precheck["axis"], precheck["after"]):
        raise CostumeMismatch("实际 PNG 未显示预检指定的结构变化，仅换颜色不能通过")
    if re.search(r"(只|仅)(?:更换|改变|变更|换|改|有)(?:了)?(?:配色|颜色|色彩)|(?:结构|轮廓|剪裁)(?:完全)?(?:相同|未变|不变)", str(visual.get("difference", ""))):
        raise CostumeMismatch("实际观察仅换颜色或结构未变，退回重绘")
    if not nonempty(visual.get("difference")):
        raise ValueError("须记录和正确原帧同一景别可见的结构差异")


# The source assessment concerns the subject of this asset, never other outfits
# mentioned in the project's background or the proposed redesign.
GARMENT_SLOT = {"outer": "外搭", "upper": "上装", "lower": "下装", "onePiece": "连身"}
PURPOSE = {"正式场合": r"正式(?:出席|场合|宴会|感|着装)|正装|礼服|宴会|晚宴|formal (?:event|attire|dress code)|black.tie",
           "通勤": r"通勤|commut(?:e|ing)"}
AMBIGUOUS = re.compile(r"可能|二选一|任选|或者|可穿|不确定|看不清|遮挡|并非|误标|换装前|先穿|换上|换下|没有穿|未穿|不穿|不能穿|禁止|而非|(?<=\w)或(?=\w)|\b(?:or|not|without|either)\b", re.I)
OPTIONS = re.compile(r"不限(?:品类|裙裤)|(?:均可|皆可|任选|二选一)|either.+?or", re.I)
WITHOUT_ACCESSORY = re.compile(r"\bwithout\s+(?:(?:a|an|the|any)\s+)?(?:belts?|ties|gloves?|"
                               r"scar(?:f|ves)|necklaces?|hats?|earrings?|bags?)\b", re.I)
OTHER_PERSON = re.compile(r"旁边|身旁|背景中|另一(?:人|位|名)|对面|橱窗|看着|手捧|手持|拿着|(?:替|帮|为)[^，。；]{1,12}(?:挑选|挑了|购买|买了|选购)|beside|mannequin", re.I)
SELF = re.compile(r"身穿|身着|穿着|穿上|衣着|须穿|必须穿|要求穿|着装为|wear(?:s|ing)\s+", re.I)
COLORS = re.compile(r"(粉|红|蓝|黑|白|紫|绿|黄)(?:色(?:系)?(?=[^，。；、]{0,8}(?:裙|裤|袍))|(?=裙|裤|袍))")


def compatible_category(required, selected):
    return (required == "free" or required == selected
            or required == "skirted" and selected in ("dress", "skirt"))


def primary_category(text):
    # The skirt body and hem of a qipao are parts of that same garment.
    text = re.sub(r"旗袍的?(?:裙身|裙摆|裙裾)", "旗袍", text)
    # Evening wear can include suits. A one-piece or explicitly skirted
    # silhouette identifies a gown, independently of the character.
    text = re.sub(r"(?:一件式|连身式?|连衣式?|拖地裙摆)[^，。；、\n]{0,10}晚礼服", "晚礼裙", text)
    terms = categories(text)
    if re.search(r"半身裙|半裙|分体裙|\bskirt\b", text, re.I) and not re.search(r"礼裙|连衣裙|\bgown\b", text, re.I):
        terms.discard("dress")
        terms.add("skirt")
    if not re.search(r"礼裙|连衣裙|连身裙|婚纱|\bdress(?:es)?\b|\bgowns?\b", text, re.I):
        if "dress" in terms:
            terms.remove("dress")
            terms.add("skirted")
        elif re.search(r"(?<!围)裙(?:女|男|宾客|子)|穿裙", text) and "skirt" not in terms:
            terms.add("skirted")
    if "婚纱" in text:
        terms.add("dress")
    if "旗袍" in text:
        terms.add("旗袍")
    return terms


def category_name(label):
    terms = primary_category(label)
    return next(iter(terms)) if len(terms) == 1 else label


# Garments that can go over many different looks constrain only their own slot.
LAYER_ITEMS = {"白大褂": "outer", "反光背心": "outer", "防弹背心": "outer", "围裙": "outer",
               "雨衣": "outer", "防护服": "onePiece", "连体工装": "onePiece"}

# Split coordinated clauses only when the next phrase introduces another wearer.
WEAR_PREDICATE = r"(?:(?:must|shall|should|has to|have to|is required to|are required to)\s+(?:not\s+)?wear|wears?|(?:is|are)\s+(?:wearing|dressed in))\b"
WEARER = re.compile(r"\b" + WEAR_PREDICATE, re.I)
# Include capitalized non-ASCII names in English prose (e.g. Latin accents).
NAME_WORD = r"(?:[A-Z]|[^\x00-\x7f\W\d_])[^\W\d_]*(?:[-’'][^\W\d_]+)*"
PERSON_NAME = re.compile(NAME_WORD + r"(?:\s+" + NAME_WORD + r")*")
NEXT_WEARER = re.compile(r"(?:,\s*(?:(?i:and|but)\s+)?|\s+(?i:and|but|while|whereas)\s+)(?=(?:"
                         + PERSON_NAME.pattern + r"|(?i:she|he|they))\s+(?i:" + WEAR_PREDICATE + "))")


def wardrobe_clauses(text):
    for sentence in re.split(r"(?<=[.;!?。；！？\n])\s*", text):
        start = 0
        for match in NEXT_WEARER.finditer(sentence):
            if WEARER.search(sentence[start:match.start()]):
                yield sentence[start:match.start()]
                start = match.end()
        if sentence[start:]:
            yield sentence[start:]


POSSESSIVES = {"he": "his", "she": "her", "they": "their"}
# These verbs establish a person as the subject even if this sentence says nothing about clothing.
PERSON_ACTION = re.compile(r"\b(?:enter|arrive|leave|walk|run|return|approach|sit|stand|speak|say|"
                           r"greet|meet|watch|join|wait|smile|nod|look|turn|follow|ask|answer|cross|wave|step)"
                           r"(?:s|es|d|ed|ing)?\b|\b(?:left|sat|stood|said|spoke|met|ran|came)\b", re.I)
PERSON_OBJECT = re.compile(r"\b(?:meet|greet|join|follow|ask|watch|met|with|beside)(?:s|ed)?\s*$", re.I)
POSSESSIVE_ACTION = re.compile(r"[a-z]+(?:s|ed)\s+(?:his|her|their|himself|herself|themselves)\b", re.I)
SENTENCE_OPENERS = {"a", "an", "the", "at", "in", "on", "when", "as", "after", "before",
                    "then", "meanwhile", "later", "he", "she", "they", "it", "his", "her", "their"}


# Clause markers aren't part of the following person's name. Keep complete multi-word
# names after them, including accented names and names on either side of a comma.
CLAUSE_MARKERS = SENTENCE_OPENERS | {"although", "while", "once", "since", "until", "whenever",
                                     "because", "if", "unless", "though"}


def narrative_subject(text):
    words = text.strip().split()
    while (len(words) > 1 and words[0].casefold() in CLAUSE_MARKERS
           and (words[1][:1].isupper() or words[1].casefold() in POSSESSIVES)):
        words.pop(0)
    return " ".join(words)


def outfit_clauses(sentence):
    # Split at a comma only if what follows has its own subject and predicate.
    return re.split(r",\s*(?=(?:(?i:he|she|they)|" + PERSON_NAME.pattern + r")\s+[a-z]+\b)", sentence)


def possible_wearers(people, possessive):
    # A name is not pronoun evidence. Keep every person who has not been
    # excluded by the text, including people for whom we have no pronoun yet.
    return {person for person, forms in people.items() if not forms or possessive in forms}


def sole(people):
    return next(iter(people)) if len(people) == 1 else "unclear"


def wearer_text(member, text, people, *, first_field):
    """Keep the garment owner's observations and retain ambiguous source clauses for frame review."""
    character = member.get("character") or {}
    if not text or character.get("subjectKind") == "group":
        return text, []
    labels = [s.strip() for s in (member.get("name"), character.get("personName"), character.get("parentAssetName"))
              if nonempty(s)]
    names = {s.casefold() for s in labels}
    named_member = any(label[0].isupper() and PERSON_NAME.fullmatch(label) for label in labels)
    name_words = {word for name in names for word in re.findall(r"[^\W\d_]+", name)}

    def named_owner(raw):
        if raw.casefold() in names:
            return "self"
        if (named_member and raw[:1].isupper() and PERSON_NAME.fullmatch(raw)
                and not name_words.intersection(re.findall(r"[^\W\d_]+", raw.casefold()))):
            return "other:" + raw.casefold()
        return "unclear"

    retained, unresolved = [], []
    changed = False
    for sentence in wardrobe_clauses(text):
        subjects = set()
        for clause in outfit_clauses(sentence):
            narrative = NARRATIVE_OUTFIT.search(clause)
            predicate = WEARER.search(clause) or narrative
            if not predicate:
                retained.append(clause)
                pronoun = re.match(r"\s*(he|she|they)\b", clause, re.I)
                if pronoun:
                    # "Name enters, he nods" supplies a local antecedent even
                    # when earlier sentences introduced other characters.
                    who = sole(subjects or people)
                    if who != "unclear":
                        people[who].add(POSSESSIVES[pronoun[1].casefold()])
                mentioned = set()
                for match in PERSON_NAME.finditer(clause):
                    raw = narrative_subject(match[0])
                    if not raw[0].isupper() or raw.casefold() in CLAUSE_MARKERS:
                        continue
                    before, after = clause[:match.start()], clause[match.end():].lstrip()
                    if (raw.casefold() in names or PERSON_ACTION.match(after) or POSSESSIVE_ACTION.match(after)
                            or re.match(r"and\s+" + PERSON_NAME.pattern + r"\b", after)
                            or PERSON_OBJECT.search(before)):
                        mentioned.add(named_owner(raw))
                    elif not before.strip() and re.match(r"[a-z]+\b", after):
                        mentioned.add("unclear")
                for person in mentioned:
                    people.setdefault(person, set())
                if mentioned:
                    subjects = mentioned
                continue
            raw = narrative_subject(clause[:predicate.start()].strip(" ,:"))
            subject = raw.casefold()
            if narrative and predicate == narrative and narrative["possessive_subject"]:
                actor = None  # "His jacket..." mentions the garment and has no actor.
            elif subject in {"the character", "this character"}:
                actor = "self"
            elif subject in POSSESSIVES:
                actor = sole(possible_wearers(people, POSSESSIVES[subject])) if people or not first_field else "self"
            elif not subject:
                actor = sole(people) if people or not first_field else "self"
            else:
                subjects = {named_owner(part) for part in re.split(r"\s+and\s+", raw, flags=re.I)}
                for person in subjects:
                    people.setdefault(person, set())
                actor = "self" if "self" in subjects else sole(subjects)
            if actor is not None and actor != "unclear":
                forms = people.setdefault(actor, set())
                if subject in POSSESSIVES:
                    forms.add(POSSESSIVES[subject])
            owner = actor
            handling = narrative and predicate == narrative and narrative["possessive"]
            if handling:
                # Adjusting a garment establishes an action, not who wears it.
                # Keep independently observed outfits and let the window resolve
                # this source sentence from wardrobe evidence or the actual frame.
                owner = "unclear"
            elif narrative and predicate == narrative and narrative["possessive_subject"]:
                owner = sole(possible_wearers(people, narrative["possessive_subject"].casefold()))
            if (WEARER.search(clause, predicate.end()) or NARRATIVE_OUTFIT.search(clause, predicate.end())
                    or narrative and narrative.start() < predicate.start()):
                owner = "unclear"
            if owner == "self":
                retained.append(clause)
            else:
                changed = True
                if owner == "unclear":
                    unresolved.append(sentence.strip() if handling else clause.strip())
    return (" ".join(retained) if changed else text), unresolved


def wardrobe_fields(member, owners):
    character = member.get("character") or {}
    for key in ("description", "outfit", "costume", "clothing", "wardrobe"):
        value = (member if key == "description" else character).get(key)
        if nonempty(value):
            kept, unclear = wearer_text(member, value, owners, first_field=key == "description")
            yield key, value, kept, unclear


def wardrobe_member(member):
    result = dict(member)
    character = dict(member.get("character") or {})
    unresolved = []
    for key, _, kept, unclear in wardrobe_fields(member, {}):
        (result if key == "description" else character)[key] = kept
        unresolved.extend(unclear)
    if character:
        result["character"] = character
    return result, unresolved


def scoped_constraints(members, review):
    text = review.get("constraints") or ""
    if not text or not members or not (WEARER.search(text) or NARRATIVE_OUTFIT.search(text)):
        return text
    statements = []
    for member in members:
        owners = {}
        # When a review quotes a source field, use that field's original discourse context.
        readings = [(kept, unclear) for _, original, kept, unclear in wardrobe_fields(member, owners)
                    if original.strip() == text.strip()]
        if readings and all(value == readings[0] for value in readings):
            kept, unclear = readings[0]
        elif readings:
            kept, unclear = "", [text]
        else:
            kept, unclear = wearer_text(member, text, owners, first_field=False)
        if unclear and not (review.get("sourceAssessment") or {}).get("resolution"):
            raise ValueError("请核对 constraints 中穿戴者不明的原句：" + " ".join(unclear))
        if kept:
            statements.append(kept)
    return "\n".join(dict.fromkeys(statements)) or "此段文字未给本组增加已确认的穿搭要求。"


def assess_members(members, *, story_colors=False):
    evidence, families, colors, occasions, uncertain = {}, set(), set(), set(), []
    layers = {}
    ambiguous_sentences = {}
    for original in members:
        m, ambiguous = wardrobe_member(original)
        if ambiguous:
            uncertain.append(m["assetId"])
            ambiguous_sentences[m["assetId"]] = ambiguous
        name, desc = m.get("name") or "", m.get("description") or ""
        character = m.get("character") or {}
        clothing = [character.get(k) for k in ("outfit", "costume", "clothing", "wardrobe")]
        source = [name, *(s for s in clothing if nonempty(s))]
        notes = [s.strip() for s in re.split(r"[。；;！？!?\n]|(?<!\d)\.(?!\d)", desc) if s.strip()]
        subject_notes = []
        after_other = False
        subject_names = tuple(filter(None, (name, "本角色", "该角色", "主体人物")))
        for note in notes:
            other = OTHER_PERSON.search(note)
            subject = note[:other.start()] if other else note
            ambiguous_owner = after_other and not subject.startswith(subject_names)
            after_other = bool(other) or ambiguous_owner
            garment = primary_category(subject)
            layer = any(x in subject for x in LAYER_ITEMS)
            if (ambiguous_owner or (other and not SELF.search(subject) and not re.search(r"[,，]\s*(?:她|他|其)?\s*$", subject)
                                    and not subject.startswith(("穿", "着")))):
                if garment or layer:
                    uncertain.append(m["assetId"])
                continue
            subject_notes.append(subject)
            if OPTIONS.search(subject) and len(garment) >= 2:
                continue
            if garment or layer or SELF.search(subject) or AMBIGUOUS.search(subject) or re.match(r"^(?:着|穿|服装|装束|搭配)", subject):
                source.append(subject)
        text = "。".join(source)
        # An omitted accessory does not make the main garment's category uncertain.
        category_evidence = WITHOUT_ACCESSORY.sub("", text) if story_colors else text
        garment = primary_category(text)
        subject_text = "。".join(subject_notes)
        scope_only = re.search(r"(?:只需|只要求|只限定|仅要求|仅限)[^，。；]{0,12}(?:正式|得体|通勤)|不限定?(?:服装)?品类|裙裤均可", subject_text)
        if scope_only and not re.search(r"须保留|必须穿|规定穿", subject_text):
            # A reference may wear a dress even when the brief only asks for formality.
            garment = set()
        pieces = {} if scope_only and not garment else {slot: item for item, slot in LAYER_ITEMS.items() if item in text}
        if any(slot in layers and layers[slot] != item for slot, item in pieces.items()):
            uncertain.append(m["assetId"])
        layers.update(pieces)
        if ((AMBIGUOUS.search(category_evidence) and (garment or pieces)) or len(garment) > 1
                or (not scope_only and not garment and not pieces and (SELF.search(text) or any(clothing) or re.search(r"服饰|制服|套装|工装|盔甲|戏服|甲胄", text))
                    and not re.search(r"正装|礼服|正式|formal attire", text, re.I)
                    and not (story_colors and any(clothing) and all(
                        nonempty(value) and NARRATIVE_OUTFIT.match(value) and any(source_color_pairs(value, {}))
                        for value in clothing if value)))):
            uncertain.append(m["assetId"])
        families.update(garment)
        if not scope_only and not story_colors:
            colors.update(COLORS.findall(text))
        occasions.update(p for p, pattern in PURPOSE.items() if re.search(pattern, name + "。" + desc, re.I))
        evidence[m["assetId"]] = "；".join(filter(None, [name, desc, *[s for s in clothing if nonempty(s)]])) or "须查本成员原帧"
    keep = sorted(occasions)
    if len(colors) == 1 and families:
        keep.append(next(iter(colors)) + "色系")
    if families.intersection({"dress", "skirt"}):
        families.discard("skirted")
    if len(families) > 1 or len(colors) > 1:
        uncertain = list(evidence)
    return {"category": next(iter(families)) if len(families) == 1 and not uncertain else "free",
            "purpose": "、".join(sorted(occasions)) or "按本场剧情", "mustKeep": keep,
            "editable": "按场次和已确认的穿戴状态调整有依据的部位",
            "memberEvidence": evidence, "needsReview": sorted(set(uncertain)),
            **({"ambiguousSentences": ambiguous_sentences} if ambiguous_sentences else {}),
            **({"requiredPieces": layers} if layers else {})}


def resolve_assessment(draft, review, brief):
    """Use the executor's source observations before looking at its proposed outfit."""
    if not isinstance(review, dict):
        raise ValueError("请先核对本组原帧与服饰设计")
    decision = review.get("sourceAssessment")
    rule = {k: v for k, v in draft.items() if k != "needsReview"}
    if decision is not None:
        checked = requirement_for({"costumeRequirement": decision}, draft["memberEvidence"])
        if (draft["needsReview"] or (draft["category"] != "free" and checked["category"] != draft["category"])
                or not set(draft["mustKeep"]).issubset(checked["mustKeep"])
                or any(checked.get("requiredPieces", {}).get(k) != v for k, v in draft.get("requiredPieces", {}).items())):
            if not nonempty(decision.get("resolution")):
                raise ValueError("请逐成员查同装镜头，在 resolution 记录图文冲突及裁定依据")
        rule = dict(checked)
    elif draft["needsReview"]:
        sentences = draft.get("ambiguousSentences", {})
        detail = "；".join(f"{asset}：{' '.join(lines)}" for asset, lines in sentences.items())
        raise ValueError("本组来源含不同穿搭或图文歧义，执行窗口须查同装镜头并记录 sourceAssessment，必要时拆组 " + detail)
    original = review.get("originalOutfit", "") if review.get("source") == "frame" else ""
    visible = primary_category(original)
    if decision is None and rule["category"] != "free" and any(
            not (compatible_category(rule["category"], v) or compatible_category(v, rule["category"])) for v in visible):
        raise ValueError("参考画面与成员描述的品类不同，请查同装镜头并记录 sourceAssessment")
    # A visual fact alone (for example, a skirt worn to an ordinary reception)
    # does not lock the look. Use the worker's explicit story/continuity finding.
    if decision is None:
        constraints = review.get("constraints") or ""
        normative = re.search(r"须保留|必须穿|剧情限定|剧情要求|同装连续|规定穿|must (?:wear|retain)", constraints, re.I)
        required = primary_category(constraints) if normative else set()
        if required and not AMBIGUOUS.search(constraints):
            if len(required) != 1:
                raise ValueError("剧情约束列出多个品类，请查同装镜头并记录 sourceAssessment")
            selected = next(iter(required))
            if compatible_category(rule["category"], selected):
                rule["category"] = selected
            elif not compatible_category(selected, rule["category"]):
                raise ValueError("剧情约束与组内材料有分歧，请查同装镜头并记录 sourceAssessment")
        if required and visible and not any(compatible_category(v, r) or compatible_category(r, v) for v in visible for r in required):
            raise ValueError("剧情约束与参考画面有分歧，请查同装镜头并记录 sourceAssessment")
    if brief.get("costumeLocalization") == "keep":
        original_pieces = {slot: item for item, slot in {**LAYER_ITEMS, "毛衣": "upper", "衬衫": "upper",
                           "夹克": "outer", "半身裙": "lower"}.items() if item in original}
        if original_pieces:
            rule["requiredPieces"] = {**rule.get("requiredPieces", {}), **original_pieces}
    if brief.get("costumeLocalization") == "keep" and rule["category"] == "free":
        if len(visible) == 1:
            rule["category"] = visible.pop()
        elif not rule.get("requiredPieces"):
            raise ValueError("须从可见穿搭或查证后的文字依据确定保留原服的范围")
    return rule


def inferred_design(review):
    if not isinstance(review, dict) or not nonempty(review.get("outfit")) or review.get("designedCategory"):
        return review
    found = primary_category(review["outfit"])
    if len(found) == 1:
        return dict(review, designedCategory=found.pop())
    if not found and (any(item in review["outfit"] for item in LAYER_ITEMS) or re.search(r"上衣|衬[衣衫]|夹克|[外大]套|针织衫|shirt|jacket", review["outfit"], re.I)):
        return dict(review, designedCategory="分层穿搭")
    return review


def check_pieces(rule, text, pieces):
    required = rule.get("requiredPieces", {})
    if not isinstance(required, dict) or set(required) - GARMENT_SLOT.keys():
        raise ValueError("服装部位须属于 onePiece、upper、lower、outer")
    if not required:
        return
    if pieces is not None and not isinstance(pieces, dict):
        raise ValueError("本套有必留衣件，请登记本次各部位的实际衣件")
    for slot, item in required.items():
        seen = any(not re.search(r"(?:脱下|脱掉|不穿|未穿|没穿|没有|去掉|取消|不保留|without)\s*$", text[:m.start()], re.I)
                   for m in re.finditer(re.escape(item), text, re.I))
        if not seen or (pieces is not None and pieces.get(slot) != item):
            raise CostumeMismatch(f"{GARMENT_SLOT[slot]}须保留{item}，请核对穿搭及可见结构")


# Extract only literal, mandatory colour phrases. The executor supplies the
# open-vocabulary decision for idioms, other languages, and visual continuity.
EXPLICIT_COLOR = re.compile(
    r"(?:必须|须|务必|规定|剧情要求|要求)(?:始终|继续)?(?:身穿|穿着|穿|身着|保留|使用|采用)"
    r"(?:一件|一袭|同一件)?((?:(?!色|并|搭配|佩戴|换|可以|或者|以及|与|的)[\u4e00-\u9fffA-Za-z]){1,12}色)(?!彩|调)")
COLOR_NEGATION = re.compile(r"(?:取消|不能|不得|无需|不必|未|非|不|没有|并非|禁止|without\s+|not\s+|no\s+|instead of\s+)(?:穿|用|是|为)?\s*$", re.I)


# Normalise equivalent wording across an English brief and a Chinese design.
# Other CSS colours and the executor's own shade names keep their original names.
COLOR_ALIASES = dict(red="红色", blue="蓝色", green="绿色", black="黑色", white="白色",
                     pink="粉色", yellow="黄色", orange="橙色", purple="紫色", brown="棕色",
                     grey="灰色", gray="灰色", navy="藏青色", gold="金色", silver="银色")
GARMENT_ALIASES = {"gown": "礼裙", "dress": "礼裙", "trousers": "裤装", "pants": "裤装",
                   "skirt": "半身裙", "shirt": "衬衫", "jacket": "夹克", "coat": "外套", "robe": "长袍", "suit": "西装"}
ENGLISH_REQUIRED = re.compile(r"\b(?:must|has to|is required to|shall)\s+wear\b", re.I)
MODIFIER = r"(?!(?:a|an|the|in|on|with|without|beside|holding|carrying|his|her|their|and|or)\b)[a-z-]+"
GARMENT_PHRASE = re.compile(r"\s*(?:an?\s+|the\s+)?(?P<modifiers>(?:" + MODIFIER + r"\s+){1,8}?)(?P<garment>"
                            + "|".join(GARMENT_ALIASES) + r")\b", re.I)
# A possessive object of an action is retained for review, not as a wearing fact.
NARRATIVE_OUTFIT = re.compile(
    r"(?:\b(?:enter(?:s|ed)?|arrive[sd]?|appear(?:s|ed)?|walk(?:s|ed)?|sits?|stands?)\s+in"
    r"|\b[a-z]+\s+(?P<possessive>his|her|their)"
    r"|(?:^|(?<=[.!?;。；]))\s*(?P<possessive_subject>his|her|their))"
    + GARMENT_PHRASE.pattern, re.I)
NEGATIVE_PHRASE = r"without|except|not|no|instead of"
LIST_BOUNDARY = re.compile(r"\s*(,\s*(?:and\b|or\b)?|\b(?:and|or|with|over|under|" + NEGATIVE_PHRASE + r")\b)\s*", re.I)
END_REQUIREMENT = re.compile(r"[.;!?。；\n]|\b(?:but|beside|"
                             r"while|whereas|who|she|he|they|may|can|should|must|shall|optionally)\b", re.I)
CHINESE_WEAR = re.compile(r"(?:必须|务必|剧情要求|要求|须)(?:身穿|穿着|穿|身着|保留)")
CHINESE_GARMENTS = ("晚礼裙", "礼裙", "连衣裙", "半身裙", "裙", "夹克", "外套", "长袍", "衬衫", "西裤", "长裤")
CHINESE_COLOR = "[" + "".join(sorted({v[0] for v in COLOR_ALIASES.values()})) + "]"
CHINESE_COLORED_PIECE = re.compile(r"(?:一件|一条|一袭)?(" + CHINESE_COLOR
                                   + r")色?(?:的)?(" + "|".join(CHINESE_GARMENTS) + ")")
SHORT_COLOR = re.compile(CHINESE_COLOR + "(?=" + "|".join(CHINESE_GARMENTS) + ")")
WARDROBE_WORDS = {**COLOR_ALIASES, **GARMENT_ALIASES}
WARDROBE_TOKENS = re.compile(r"\b(?:" + "|".join(WARDROBE_WORDS) + r")\b", re.I)


def wardrobe_text(text):
    text = WARDROBE_TOKENS.sub(lambda m: WARDROBE_WORDS[m[0].lower()], text)
    return SHORT_COLOR.sub(lambda m: m[0] + "色", text)


def source_color_pairs(text, entries, *, include_observed=True):
    from PIL.ImageColor import colormap
    colors = set(colormap) | {entry["color"].casefold() for entry in entries.values()}
    if include_observed:
        for match in NARRATIVE_OUTFIT.finditer(text):
            if match["possessive"]:
                continue
            for word in match["modifiers"].casefold().split():
                if word in colors:
                    yield wardrobe_text(match["garment"]), wardrobe_text(word)
    for required in ENGLISH_REQUIRED.finditer(text):
        subject = re.split(r"[.;!?。；\n]", text[:required.start()])[-1]
        if OTHER_PERSON.search(subject):
            continue
        body = END_REQUIREMENT.split(text[required.end():], maxsplit=1)[0]
        parts = LIST_BOUNDARY.split(body)
        excluded = False
        for i in range(0, len(parts), 2):
            before = parts[i-1].strip().lower() if i else ""
            after = parts[i+1] if i+1 < len(parts) else ""
            if re.fullmatch(NEGATIVE_PHRASE, before):
                excluded = True
            elif before.startswith(","):
                excluded = False
            if excluded or re.search(r"\bor\b", before + " " + after, re.I):
                continue
            garment = GARMENT_PHRASE.match(parts[i])
            if garment and not re.search(r"\b(a|an|the|carry|carries|carrying|hold|holds|holding|"
                                         r"on|in|to|beside|either|or)\b", garment[1], re.I):
                for word in garment[1].lower().split():
                    if word in colors:
                        yield wardrobe_text(garment[2]), wardrobe_text(word)
    # Retain the existing review of single Chinese colour requirements. Also
    # bind each literal garment in coordinated shorthand such as 蓝裙和红夹克.
    for clause in mandatory_color_clauses(text):
        required = CHINESE_WEAR.search(clause)
        if not required or COLOR_NEGATION.search(clause[:required.start()]):
            continue
        pieces = re.split(r"以及|搭配|和|与|、", clause[required.end():])
        if len(pieces) > 1:
            for piece in pieces:
                garment = CHINESE_COLORED_PIECE.match(piece.strip())
                if garment:
                    yield garment[2], garment[1] + "色"


def member_wardrobe_text(member):
    member, _ = wardrobe_member(member)
    character = member.get("character") or {}
    return [value for value in (member.get("name"), member.get("description"),
            *(character.get(k) for k in ("outfit", "costume", "clothing", "wardrobe"))) if nonempty(value)]


def mandatory_color_clauses(text):
    for clause in re.split(r"[。.;；，,\n]", text):
        if not (OTHER_PERSON.search(clause) or AMBIGUOUS.search(clause) or OPTIONS.search(clause)):
            yield clause


def source_garment_colors(members):
    # Include the parsed evidence in the input hash. Pending approvals made before
    # this requirement was recognised must not be matched to the new assessment.
    result = {}
    for member in members:
        pairs = set()
        for text in member_wardrobe_text(member):
            pairs.update(source_color_pairs(text, {}))
        if pairs:
            result[member["assetId"]] = [list(pair) for pair in sorted(pairs)]
    return result


def story_colors(members, review, *, keep=False, redesign=False):
    entries = review.get("storyColors")
    if not isinstance(entries, dict):
        raise ValueError("请按本组剧情在服饰预检 storyColors 记录必留的衣件、颜色及依据，自由配色填空对象")
    for garment, entry in entries.items():
        if (not nonempty(garment) or not isinstance(entry, dict) or not nonempty(entry.get("color"))
                or entry["color"].strip() in ("色", "颜色", "色系") or not nonempty(entry.get("evidence"))
                or any(not part.strip() for part in garment.split("/"))):
            raise ValueError("storyColors 需逐衣件记录 color 和 evidence")
    original = review.get("originalOutfit") or ""
    if keep and review.get("source") == "frame" and re.search(r"色(?:的|系)?[^，。；]{0,8}(?:衫|裙|裤|袍|衣|服|褂|套)", original) and not entries:
        raise ValueError("项目指定保留原服，请登记原帧可确认的衣件颜色")
    entries = dict(entries)
    # Do not turn the source frame's incidental colours into obligations.
    sources = [scoped_constraints(members, review)]
    for member in members:
        sources.extend(member_wardrobe_text(member))
    for text in sources:
        for garment, color in source_color_pairs(text, entries, include_observed=keep or not redesign):
            matching = [entry for label, entry in entries.items()
                        if wardrobe_text(label.split("/")[-1]) == garment]
            if matching and not any(wardrobe_text(entry["color"]).casefold() == color.casefold() for entry in matching):
                raise CostumeMismatch(f"剧情明确指定{color}{garment}，本组服色登记不符")
            if not matching:
                entries[garment] = {"color": color, "evidence": text.strip()}
        for clause in mandatory_color_clauses(text):
            for match in EXPLICIT_COLOR.finditer(clause):
                if COLOR_NEGATION.search(clause[:match.start()]):
                    continue
                color = match[1]
                tail = clause[match.end():].strip()
                if not any(color.removesuffix("色").endswith(entry["color"].removesuffix("系").removesuffix("色"))
                           and (not tail or garment.split("/")[-1] in clause)
                           for garment, entry in entries.items()):
                    raise ValueError("请在 storyColors 按原文登记剧情指定的衣件和颜色：" + match.group())
    return entries


def check_required_palette(rule, entries):
    for feature in rule.get("mustKeep", []):
        if re.fullmatch(r"[\u4e00-\u9fff]{1,6}色系", feature) and not feature.startswith(("同一", "同", "统一")):
            color = feature.removesuffix("系")
            if not any(entry["color"].removesuffix("系") == color or
                       (color.endswith("色") and entry["color"] == color[:-1]) for entry in entries.values()):
                raise ValueError(f"已核定的{feature}须在 storyColors 对应到具体衣件")


def check_story_colors(entries, text, *, observed=None, cohorts=None):
    if not entries:
        return
    if observed is not None and (not isinstance(observed, dict) or set(observed) != set(entries)):
        raise ValueError("请从本次 PNG 按必留衣件填写 costumeVisual.colors")
    for label, entry in entries.items():
        color = wardrobe_text(entry["color"])
        garment = wardrobe_text(label.split("/")[-1])
        evidence = text
        if "/" in label:
            cohort = (cohorts or {}).get(label.rsplit("/", 1)[0])
            if not isinstance(cohort, dict) or not nonempty(cohort.get("outfit")):
                raise ValueError("请按已登记的群像分工分别描述各自的服装颜色")
            evidence = cohort["outfit"]
        if observed is not None and (not nonempty(observed[label]) or wardrobe_text(observed[label]).casefold() != color.casefold()):
            raise CostumeMismatch(f"{label}的实际颜色与剧情要求的{color}不符")
        if "/" in label:
            check_color_directions({garment: entry}, evidence)
        evidence = wardrobe_text(evidence)
        visible = False
        for phrase in re.split(r"[，,。；;：:\n]|搭配|配以|配上|配有|\b(?:with|over|under|on|and)\b", evidence, flags=re.I):
            if garment.casefold() not in phrase.casefold():
                continue
            for m in re.finditer(re.escape(color), phrase, re.I):
                if COLOR_NEGATION.search(phrase[:m.start()]):
                    continue
                # A differently coloured garment or accessory in this clause
                # cannot provide colour evidence for the required garment.
                for g in re.finditer(re.escape(garment), phrase, re.I):
                    gap = phrase[min(g.end(), m.end()):max(g.start(), m.start())]
                    if not re.search(r"色|搭|配|和|以及|而非|改为|换成|instead|\band\b", gap, re.I):
                        visible = True
        if not visible and observed is not None:
            raise ValueError(f"请在目视记录说明{label}的实际颜色与所见部位")
        if not visible:
            raise CostumeMismatch(f"请核对{label}本身的颜色，剧情要求{color}，当前穿搭或可见画面缺少对应依据")


def check_color_directions(entries, *texts):
    """Reject a conflicting garment colour elsewhere in the actual directions or observations."""
    for phrase in re.split(r"[，,。.;；：:\n]", "\n".join(texts)):
        for label, entry in entries.items():
            cohort, _, garment = label.rpartition("/")
            if cohort and cohort not in phrase:
                continue  # The complete cohort outfit is checked in check_story_colors.
            garment = wardrobe_text(garment)
            phrase = wardrobe_text(phrase)
            color = wardrobe_text(entry["color"]).casefold()
            for garment_match in re.finditer(re.escape(garment), phrase, re.I):
                before = phrase[:garment_match.start()]
                # Look from the nearest colour marker to this garment, regardless of cut or style.
                last_marker = before.rfind("色")
                if last_marker >= 0:
                    gap = before[last_marker + 1:]
                    if not re.search(r"搭|配|和|及|衬|而非|[、。；]", gap):
                        wording = before[:last_marker + 1]
                        nearest = wording[wording.rfind("色", 0, last_marker) + 1:]
                        if color not in nearest.casefold():
                            if not re.search(r"不要|禁止|不穿|避免|而非|并非|不是", nearest):
                                raise CostumeMismatch(f"{label}的配色与剧情要求的{entry['color']}不符")
                tail = phrase[garment_match.end():]
                english = re.match(r"(?:'s)?\s+(?:(?:body |main )?colou?r (?:must be|is)|(?:must be|is) (?:colou?red|dyed))\s+(.+)", tail, re.I)
                if english and color not in english[1].casefold():
                    raise CostumeMismatch(f"{label}的配色与剧情要求的{entry['color']}不符")
                attribute = re.match(r"(?:的)?(?:本身|整体|主体|主色|颜色)?(?:呈现|呈|为|是|使用|采用|应为|实际为|仍为)\s*(.+)", tail)
                if attribute and "色" in attribute[1] and color not in attribute[1].casefold():
                    raise CostumeMismatch(f"{label}的实际配色与剧情要求的{entry['color']}不符")
            change = re.search(r"改成|改为|换成|换穿|重新着色|recolou?r|change (?:it |the colou?r )?to", phrase, re.I)
            if change:
                subject = phrase[:change.start()].strip()
                target = phrase[change.end():]
                generic = re.fullmatch(r"(?:请|把|将|再|全部|整体|衣服|衣着|服装|主色|颜色|本稿|本次|统一|\s)*", subject)
                if (garment in subject or generic) and ("色" in target or change[0][0].isascii()) and color not in target.casefold():
                    raise CostumeMismatch(f"{label}另有相冲突的改色要求，剧情要求{entry['color']}")
