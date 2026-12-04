"""Validate the execution window's wardrobe comparison before issuing a prompt."""
import hashlib
import re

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


def check_costume(review, project_dir, scope, members, brief):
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
    return rule


def requirements(plan):
    if plan.get("environment") != "test":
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
    def family(label):
        terms = categories(label)
        return next(iter(terms)) if len(terms) == 1 else label

    declared = family(declared)
    if expected != "free" and declared != family(expected):
        raise CostumeMismatch(f"服饰品类不符：本套要求 {expected}，登记为 {declared}")
    found = categories(text)
    separates = re.search(r"半身裙|半裙|分体裙装|\b(?:separate|two-piece) skirt\b", text, re.I)
    if (declared == "dress" and separates) or {"trousers", "dress"}.issubset(found):
        raise CostumeMismatch("服饰品类不符：出现分体裙装或互斥的裙装和裤装")
    if declared == "free":
        raise ValueError("自由设计也须登记本次实际选择的品类")
    if declared in PATTERNS and found - {declared}:
        raise CostumeMismatch(f"服饰品类不符：登记为 {declared}，可辨认的衣件或结构为 {sorted(found)}")
    if declared in PATTERNS and declared not in found:
        raise ValueError("请说明足以辨认本次品类的实际衣件或可见结构")


def current_design(design, review, rule):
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
    match_category(rule["category"], review.get("designedCategory"), outfit)
    return active or "依照本套造型设计。", history


def validate_sent(prompt, rule, review):
    # Operate on the composed instructions, excluding quoted source metadata.
    _, boundary, directions = prompt.partition("\n本组转绘设计\n")
    outfits = [line.removeprefix("成图穿搭：") for line in directions.splitlines() if line.startswith("成图穿搭：")]
    if not boundary or outfits != [review["outfit"].strip()]:
        raise ValueError("最终提示词须只有一套当前穿搭")
    directions = "\n".join(line for line in directions.splitlines() if not line.startswith("人物面部参考图（"))
    match_category(rule["category"], review["designedCategory"], directions)


def check_visible(rule, review, precheck, keep):
    visual = review.get("costumeVisual")
    if not isinstance(visual, dict) or not all(nonempty(visual.get(k)) for k in ("front", "side", "back")):
        raise ValueError("打开本次 PNG，分别记录全身正、侧、背的可见结构")
    observation = "\n".join([visual[k] for k in ("front", "side", "back")] + [review["costumeObservation"], review.get("observation", "")])
    match_category(rule["category"], visual.get("category"), observation)
    if visual["category"] != precheck["designedCategory"]:
        raise CostumeMismatch("实际 PNG 品类与本次设计不符")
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
