"""Custom One-Drop Recipes: multi-step conversion & tool chains for Vitarg."""
from __future__ import annotations
import json, os, shutil, threading, uuid
from pathlib import Path
from typing import Callable, Optional

from . import engine, tools
from .engine import ConversionError, Cancelled, Workspace, fmt_of, family

Progress = Callable[[float], None]
_noop: Progress = lambda f: None


BUILTIN_RECIPES: list[dict] = [
    {
        "id": "web_ready",
        "name": "WEB READY",
        "icon": "🌐",
        "families": ["image"],
        "steps": [
            {"kind": "tool", "id": "resize", "params": {"mode": "Exact pixels", "width": 1920, "height": 0, "no_upscale": True}},
            {"kind": "conv", "id": "webp", "params": {}},
            {"kind": "tool", "id": "metadata", "params": {}},
        ],
        "builtin": True,
    },
    {
        "id": "clean_photo",
        "name": "CLEAN PHOTO",
        "icon": "🧹",
        "families": ["image"],
        "steps": [
            {"kind": "tool", "id": "metadata", "params": {}},
            {"kind": "tool", "id": "compress", "params": {"preset": "Balanced", "max_edge": "Original"}},
        ],
        "builtin": True,
    },
    {
        "id": "discord_video",
        "name": "DISCORD 8MB",
        "icon": "🎮",
        "families": ["video"],
        "steps": [
            {"kind": "tool", "id": "target_compress", "params": {"preset": "8 MB"}},
        ],
        "builtin": True,
    },
    {
        "id": "podcast_audio",
        "name": "PODCAST MP3",
        "icon": "🎙️",
        "families": ["audio"],
        "steps": [
            {"kind": "tool", "id": "normalize", "params": {}},
            {"kind": "conv", "id": "mp3", "params": {}},
        ],
        "builtin": True,
    },
]


def _normalize_recipe(raw: dict, builtin: bool = False) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    rid = str(raw.get("id") or "").strip()
    name = str(raw.get("name") or "").strip()
    steps = raw.get("steps")
    if not name or not isinstance(steps, list) or not steps:
        return None
    if not rid:
        rid = f"custom_{uuid.uuid4().hex[:8]}"
    fams = raw.get("families") or ["image"]
    if isinstance(fams, str):
        fams = [fams]
    clean_steps = []
    for st in steps:
        if not isinstance(st, dict):
            continue
        kind = str(st.get("kind") or "").strip().lower()
        sid = str(st.get("id") or st.get("target") or "").strip().lower()
        if kind in ("tool", "conv") and sid:
            entry = {
                "kind": kind,
                "id": sid,
                "params": dict(st.get("params") or {}),
            }
            if kind == "conv":
                entry["target"] = sid
            clean_steps.append(entry)
    if not clean_steps:
        return None
    return {
        "id": rid,
        "name": name,
        "icon": str(raw.get("icon") or "⚡"),
        "families": [str(f).lower() for f in fams],
        "steps": clean_steps,
        "builtin": bool(builtin),
    }


_RECIPES_LOCK = threading.Lock()
_RECIPES_CACHE: dict[str, tuple[list[dict], dict[str, dict]]] = {}


def _clone_recipe(r: dict) -> dict:
    return {
        "id": r["id"],
        "name": r["name"],
        "icon": r["icon"],
        "families": list(r["families"]),
        "steps": [
            {**st, "params": dict(st.get("params") or {})}
            for st in r["steps"]
        ],
        "builtin": r.get("builtin", False),
    }


def _get_cached_recipes(settings=None) -> tuple[list[dict], dict[str, dict]]:
    customs = getattr(settings, "recipes", None) if settings is not None else None
    if isinstance(customs, list) and customs:
        try:
            sig = json.dumps(customs, sort_keys=True, default=str)
        except Exception:
            sig = repr(customs)
    else:
        sig = ""

    with _RECIPES_LOCK:
        cached = _RECIPES_CACHE.get(sig)
    if cached is not None:
        return cached

    out: list[dict] = []
    by_id: dict[str, dict] = {}
    for raw in BUILTIN_RECIPES:
        norm = _normalize_recipe(raw, builtin=True)
        if norm and norm["id"] not in by_id:
            out.append(norm)
            by_id[norm["id"]] = norm
    if isinstance(customs, list):
        for raw in customs:
            norm = _normalize_recipe(raw, builtin=False)
            if norm and norm["id"] not in by_id:
                out.append(norm)
                by_id[norm["id"]] = norm

    with _RECIPES_LOCK:
        if len(_RECIPES_CACHE) >= 16:
            _RECIPES_CACHE.clear()
        _RECIPES_CACHE[sig] = (out, by_id)
    return out, by_id


def all_recipes(settings=None) -> list[dict]:
    """Return built-in recipes followed by valid custom recipes from settings."""
    out, _ = _get_cached_recipes(settings)
    return [_clone_recipe(r) for r in out]


def get_recipe(recipe_id: str, settings=None) -> Optional[dict]:
    _, by_id = _get_cached_recipes(settings)
    r = by_id.get(recipe_id)
    return _clone_recipe(r) if r is not None else None


def recipes_for(paths, settings=None) -> list[dict]:
    """Return recipes applicable to the given list of file/folder paths."""
    plist = [Path(p) for p in (paths or [])]
    if not plist:
        return []
    if any(p.is_dir() for p in plist):
        return [r for r in all_recipes(settings) if "folder" in r["families"] or "any" in r["families"]]
    fams = {family(fmt_of(p)) for p in plist}
    if len(fams) != 1 or "" in fams:
        return [r for r in all_recipes(settings) if "any" in r["families"]]
    fam = next(iter(fams))
    return [r for r in all_recipes(settings) if fam in r["families"] or "any" in r["families"]]


def save_custom_recipe(settings, recipe: dict) -> dict:
    """Validate and persist a custom recipe into settings.recipes."""
    norm = _normalize_recipe(recipe, builtin=False)
    if not norm:
        raise ValueError("Invalid recipe: must include a name and at least one step.")
    builtin_ids = {r["id"] for r in BUILTIN_RECIPES}
    if norm["id"] in builtin_ids:
        norm["id"] = f"custom_{uuid.uuid4().hex[:8]}"
    existing = list(getattr(settings, "recipes", []) or [])
    updated = False
    for i, item in enumerate(existing):
        if isinstance(item, dict) and item.get("id") == norm["id"]:
            existing[i] = norm
            updated = True
            break
    if not updated:
        existing.append(norm)
    settings.recipes = existing
    if hasattr(settings, "save"):
        settings.save()
    return norm


def delete_custom_recipe(settings, recipe_id: str) -> bool:
    """Delete a custom recipe by id from settings.recipes. Built-ins cannot be deleted."""
    existing = list(getattr(settings, "recipes", []) or [])
    new_list = [r for r in existing if not (isinstance(r, dict) and r.get("id") == recipe_id)]
    if len(new_list) == len(existing):
        return False
    settings.recipes = new_list
    if hasattr(settings, "save"):
        settings.save()
    return True


class _TempSettings:
    """Proxy around Settings that redirects output to a staging directory."""

    def __init__(self, base, folder: Path):
        self._base = base
        self.output_mode = "folder"
        self.output_folder = str(folder)
        self.overwrite = "rename"

    def __getattr__(self, name: str):
        return getattr(self._base, name)


def _should_skip_resize_upscale(src: Path, params: dict) -> bool:
    if not params.get("no_upscale"):
        return False
    fmt = fmt_of(src)
    if family(fmt) != "image":
        return False
    tw = int(params.get("width", 0) or 0)
    th = int(params.get("height", 0) or 0)
    if tw <= 0 and th <= 0:
        return False
    try:
        if fmt == "svg":
            def _svg_dims(fz):
                with fz.open(str(src)) as doc:
                    r = doc[0].rect
                    return max(1, int(round(r.width))), max(1, int(round(r.height)))
            w, h = engine.with_fitz(_svg_dims)
        else:
            if fmt == "heic":
                try:
                    import pillow_heif
                    pillow_heif.register_heif_opener()
                except ImportError:
                    return False
            from PIL import Image
            with Image.open(src) as im:
                w, h = im.size
                if im.format != "PNG" or any(k in im.info for k in ("exif", "eXIf", "XML:com.adobe.xmp")):
                    ex = im.getexif()
                    if ex and ex.get(0x0112) in (5, 6, 7, 8):
                        w, h = h, w
        if tw > 0 and th > 0:
            return w <= tw and h <= th
        if tw > 0:
            return w <= tw
        if th > 0:
            return h <= th
    except Exception:
        pass
    return False


def _run_single_file_recipe(src: Path, recipe: dict, settings, progress: Progress,
                            cancel: Optional[threading.Event], custom_name: str,
                            index: int, job_id: Optional[str]) -> list[Path]:
    steps = recipe["steps"]
    n_steps = len(steps)
    with Workspace(settings, src, job_id=job_id) as ws:
        current = src
        ws_root = ws.work.resolve()
        for s_idx, step in enumerate(steps):
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            kind = step["kind"]
            sid = step["id"]
            params = dict(step.get("params") or {})
            step_prog = lambda f, si=s_idx: progress((si + f) / n_steps)
            step_dir = ws.work / f"_step_{s_idx}"
            step_dir.mkdir(parents=True, exist_ok=True)
            stg = _TempSettings(settings, step_dir)

            if kind == "conv":
                if fmt_of(current) == sid:
                    progress((s_idx + 1) / n_steps)
                    continue
                outs = engine.convert(current, sid, stg, progress=step_prog, cancel=cancel,
                                      params=params, job_id=job_id)
                if not outs:
                    raise ConversionError(f"Recipe step '{sid}' produced no output.")
                current = outs[0]
            elif kind == "tool":
                if sid == "resize" and _should_skip_resize_upscale(current, params):
                    progress((s_idx + 1) / n_steps)
                    continue
                outs, errs = tools.run_tool(sid, [current], params, stg, progress=step_prog,
                                            cancel=cancel, job_id=job_id)
                if errs:
                    raise ConversionError(errs[0][1])
                if not outs:
                    raise ConversionError(f"Recipe tool '{sid}' produced no output.")
                current = outs[0]
            else:
                raise ConversionError(f"Unknown recipe step kind: {kind}")

        if cancel is not None and cancel.is_set():
            raise Cancelled()

        ext = ".tar.gz" if current.name.lower().endswith(".tar.gz") else current.suffix
        slug = "".join(ch for ch in recipe["name"] if ch.isalnum() or ch in (" ", "-", "_")).strip() or "Recipe"
        final_name = f"{src.stem} {slug}{ext}" if not current.is_dir() else f"{src.stem} {slug}"
        dest = ws.path(final_name)
        cur_res = current.resolve()
        if ws_root in cur_res.parents:
            os.replace(current, dest)
        elif current.is_dir():
            shutil.copytree(current, dest)
        else:
            shutil.copy2(current, dest)
        published = ws.publish()

    if custom_name and custom_name.strip():
        from .rename import apply_custom_rename
        published = [Path(p) for p in apply_custom_rename([str(p) for p in published], custom_name, start_index=index)]
    progress(1.0)
    return published


def run_recipe(recipe_id: str, paths, settings, progress: Progress = _noop,
               cancel: Optional[threading.Event] = None,
               custom_name: str = "",
               job_id: Optional[str] = None):
    """Execute a recipe across all paths. Returns (outputs, errors[(name, message)])."""
    recipe = get_recipe(recipe_id, settings)
    if recipe is None:
        raise ConversionError(f"Recipe not found: {recipe_id}")
    sources = [Path(p) for p in paths]
    if not sources:
        raise ConversionError("No files provided for recipe.")

    def _worker(idx: int, src: Path, sub_prog) -> list[Path]:
        if not src.exists():
            raise ConversionError(f"Source file not found: {src}")
        return _run_single_file_recipe(
            src, recipe, settings, sub_prog, cancel,
            custom_name=custom_name, index=idx + 1, job_id=job_id,
        )

    outs, errs = engine.run_batch_tasks(sources, _worker, progress=progress, cancel=cancel)
    return tools.ToolResult(outs, errs)
