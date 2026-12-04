"""Choose and verify a single shared frame for ensemble character assets."""
import re

LAYOUT = "横版纯白背景，单镜头拍摄整群人物。所有成员在同一空间自然站位、同一比例，每人只出现一次，面貌、衣着和姿态各有区别。"
MULTIVIEW = re.compile(
    r"[三四多34]\s*(?:个)?视图|三向造型|正[、侧面与和\s]*侧[、面与和\s]*背|"
    r"(?:左侧?|左边|左部).{0,15}(?:特写|面部|正脸|头像|张脸)|"
    r"头像墙|分镜格|逐人分栏|独立头像区|每人(?:单独)?(?:画|出现)[三四两]次|(?:turnaround|contact sheet|multi[- ]?view|three[- ]view|four[- ]view)|"
    r"front[, /]+side[, /]+(?:and )?(?:back|rear)", re.I)
NEGATED = re.compile(r"(?:禁止|不要|不得|避免|无需|不需要|不使用|不设|不加|无|没有|未出现|no|without)\s*$", re.I)


def applies(members, review=None):
    if not all(m.get("type") == "character" for m in members):
        return False
    known = set()
    for member in members:
        character = member.get("character") or {}
        kind = character.get("subjectKind")
        description = member.get("description") or ""
        if kind in ("group", "individual"):
            known.add(kind)
        elif re.search(r"(?:群像|人群|众人|群体)(?:[-·（(].*)?$", member.get("name") or ""):
            known.add("group")
        elif (re.match(r"^(?:一群|一众|一队|多名|数名|数位|一批)", description)
              and not (character.get("personName") or character.get("parentAssetName"))
              and not re.search(r"簇拥|身后|背景|围[绕着住]|前景|身旁", description)):
            known.add("group")
    review = review if isinstance(review, dict) else {}
    choice = review.get("subjectKind")
    if len(known) > 1 or (choice in ("individual", "group") and known and choice not in known):
        raise ValueError("成员主体有单人和群像之分，请核对取材与分组")
    if choice == "group" and not known and not (isinstance(review.get("subjectEvidence"), str) and review["subjectEvidence"].strip()):
        raise ValueError("请在 subjectEvidence 记录原帧或描述如何表明整群人才是资产主体")
    return "group" in known or choice == "group"


class RepeatedLayout(ValueError):
    """The design or image explicitly repeats a subject or splits the scene."""


def check_layout(text):
    for match in MULTIVIEW.finditer(text):
        if not NEGATED.search(text[:match.start()]):
            raise RepeatedLayout("群像只交付一张同框群像，每人一次，请移除多视图、头像墙或逐人分栏")


def check_image(review):
    visual = review.get("groupVisual")
    if not isinstance(visual, dict):
        raise ValueError("打开群像 PNG 并填写 groupVisual，核对同一画面中实际可见的人数、站位和重复人物")
    if visual.get("singleFrame") is False or visual.get("eachPersonOnce") is False:
        raise RepeatedLayout("群像实图分栏或重复展示了同一人物，请重绘")
    if (type(visual.get("peopleCount")) is not int or visual["peopleCount"] < 2
            or visual.get("singleFrame") is not True or visual.get("eachPersonOnce") is not True
            or not isinstance(visual.get("composition"), str) or not visual["composition"].strip()):
        raise ValueError("群像验收要求多人同框、每人只出现一次，并记录实际站位")
    check_layout("\n".join((visual["composition"], review["observation"], review.get("costumeObservation", ""))))
