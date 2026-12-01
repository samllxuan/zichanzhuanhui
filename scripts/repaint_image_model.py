"""Record the disclosed generator for each output and include it in the asset map."""
import argparse
import hashlib
from collections import Counter
from pathlib import Path

if __package__:
    from .repaint_cleanup import read_record
    from .repaint_delivery import write_record
    from .repaint_lock import acquire
else:
    from repaint_cleanup import read_record
    from repaint_delivery import write_record
    from repaint_lock import acquire


def image_digest(image):
    digest = hashlib.sha256()
    with image.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def record_model(folder, image, *, tool, model=None, family=None, source=None, reference=None, requested=None):
    if model == "gpt-image":
        family, model = "gpt-image", None
    if (model or family or source) and not (source and reference):
        raise ValueError("记录模型或系列时须提供来源及对应的调用或图片元数据字段")
    digest = image_digest(image)
    path = folder / "image-models" / (digest + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    with (path.parent / ".lock").open("a+b") as lock:
        acquire(lock)
        previous = read_record(path) if path.exists() else {}
        if previous and previous["sha256"] != digest:
            raise ValueError("生成记录与成图摘要不一致")
        record = dict(previous, sha256=digest, tool=tool)
        for key, value in (("tool", tool), ("modelId", model), ("family", family), ("requestedModel", requested)):
            if value and previous.get(key) and previous[key] != value:
                raise ValueError(f"同一成图已有不同的 {key} 记录")
            record[key] = value or previous.get(key)
        # Keep the source of a confirmed model when a later invocation only knows the family.
        if not previous.get("modelId") or model:
            if source:
                record["source"] = source
            if reference and (source or not record.get("source")):
                record["reference"] = reference
        record["status"] = "reported" if record["modelId"] else "version-undisclosed"
        write_record(path, record)
    return record


def attach_models(manifest):
    data = read_record(manifest)
    by_path = {}
    counts = Counter()
    for asset in data["assets"]:
        name = asset.get("imagePath")
        if not name:
            continue
        if name not in by_path:
            digest = image_digest(manifest.parent / name)
            path = manifest.parent / "image-models" / (digest + ".json")
            record = read_record(path) if path.exists() else {"sha256": digest, "modelId": None, "status": "unrecorded"}
            if record["sha256"] != digest:
                raise ValueError(f"成图与生成记录摘要不符 {name}")
            by_path[name] = record
        record = by_path[name]
        for key in ("outputSha256", "imageSha256"):
            if asset.get(key) and asset[key] != record["sha256"]:
                raise ValueError(f"交付清单与成图摘要不符 {name}")
        prior = asset.get("imageGeneration")
        if record["status"] == "unrecorded" and prior and prior.get("sha256") == record["sha256"]:
            record = prior
        asset["imageGeneration"] = record
        counts[record["status"]] += 1
    write_record(manifest, data)
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    save = commands.add_parser("record")
    save.add_argument("run_folder", type=Path)
    save.add_argument("image", type=Path)
    save.add_argument("--tool", required=True)
    save.add_argument("--model", help="本次图像生成响应或成图元数据实际披露的型号")
    save.add_argument("--family")
    save.add_argument("--source", choices=("generation-response", "image-metadata"))
    save.add_argument("--reference", help="生成调用标识与字段名，或成图元数据字段名")
    save.add_argument("--requested", help="本次请求显式指定的图像模型")
    attach = commands.add_parser("attach")
    attach.add_argument("asset_map", type=Path)
    args = parser.parse_args()
    if args.command == "record":
        record_model(args.run_folder, args.image, tool=args.tool, model=args.model, family=args.family,
                     source=args.source, reference=args.reference, requested=args.requested)
    else:
        for status, count in attach_models(args.asset_map).items():
            print(f"{status}: {count}")


if __name__ == "__main__":
    main()
