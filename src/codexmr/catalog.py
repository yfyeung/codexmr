"""Build a routed catalog from the installed Codex and local provider settings."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

ROUTE = "codex-upstream/"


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
    # Expose new models as soon as the user upgrades the global Codex.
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


def refresh(binary, provider, cache):
    env = os.environ.copy()
    env.pop("MODELROUTER_API_KEY", None)
    raw = subprocess.run([binary, "debug", "models", "--bundled"], check=True, env=env,
                         stdout=subprocess.PIPE, timeout=30)
    native = json.loads(raw.stdout)
    rows = catalog_rows(native)
    visible = [row for row in rows if row.get("visibility") == "list"]
    configured = provider.get("models", [])
    if not isinstance(configured, list) or any(not isinstance(m, str) or not m for m in configured):
        raise ValueError("模型配置中的 models 必须为模型 ID 列表")
    # A custom model also needs Codex's complete catalog schema. Inherit a
    # visible model's defaults, without its display name or upgrade target.
    template = (visible or rows)[0]
    requested = dict.fromkeys(m.removeprefix(ROUTE) for m in configured)
    if not requested:
        requested.update(dict.fromkeys(row["slug"] for row in visible))
    served = [dict(template, slug=ROUTE + model, display_name=model, description=model,
                   visibility="list", upgrade=None) for model in requested]
    result = merge_catalog(dict(native, models=served), native)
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
