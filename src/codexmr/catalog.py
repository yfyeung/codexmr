"""Build a routed catalog from the installed Codex and the active gateway."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import urllib.request

ROUTE = "codex-upstream/"
LOCAL_HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def global_codex(prefix):
    """Search PATH anew, skipping the Codex shipped by the old migration bundle."""
    old = (prefix / "payload/codex").resolve()
    for directory in os.get_exec_path():
        entry = shutil.which("codex", path=directory)
        if entry and not Path(entry).resolve().is_relative_to(old):
            return os.path.abspath(entry)
    raise RuntimeError("请先安装全局 Codex：npm install -g @openai/codex@latest")


def catalog_rows(data):
    rows = data.get("models") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError("模型目录为空或格式有误")
    if any(not isinstance(row, dict) or not isinstance(row.get("slug"), str)
           or not row["slug"] for row in rows):
        raise ValueError("模型目录中的条目缺少模型 ID")
    return rows


def merge_catalog(served, native):
    gateway = catalog_rows(served)
    originals = {row["slug"]: row for row in catalog_rows(native)}
    slugs = {row["slug"] for row in gateway}
    rows = list(gateway)
    # Magpie accepts provider/model for a model even before it is in its menu.
    if any(slug.startswith(ROUTE) for slug in slugs):
        for slug, row in originals.items():
            routed = ROUTE + slug
            if row.get("visibility") == "list" and routed not in slugs:
                rows.append({"slug": routed})
                slugs.add(routed)

    merged = []
    for row in rows:
        slug = row["slug"]
        model = originals.get(slug[len(ROUTE):]) if slug.startswith(ROUTE) else None
        if model is None:
            merged.append(row)
            continue
        routed = dict(model, slug=slug)
        upgrade = model.get("upgrade")
        if isinstance(upgrade, dict) and isinstance(upgrade.get("model"), str):
            target = ROUTE + upgrade["model"]
            routed["upgrade"] = dict(upgrade, model=target) if target in slugs else None
        merged.append(routed)
    return dict(served, models=merged)


def refresh(binary, gateway_url, cache, key):
    raw = subprocess.run([binary, "debug", "models", "--bundled"], check=True,
                         stdout=subprocess.PIPE, timeout=30)
    native = json.loads(raw.stdout)
    request = urllib.request.Request(gateway_url + "/codex/models",
                                     headers={"Authorization": "Bearer " + key})
    with LOCAL_HTTP.open(request, timeout=20) as response:
        result = merge_catalog(json.load(response), native)
    cache.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".catalog-", dir=cache.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(result, out, ensure_ascii=False, separators=(",", ":"))
            out.write("\n")
        os.replace(temp, cache)
    finally:
        Path(temp).unlink(missing_ok=True)
    return result
