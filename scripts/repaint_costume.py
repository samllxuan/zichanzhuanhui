"""Validate the execution window's wardrobe comparison before issuing a test prompt."""
import hashlib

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
        raise ValueError("测试服人形角色出图前须提供 --costume-review，先核对本组原片与服饰设计")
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
