"""Video adapters are shared files with per-file settings in the studio database."""
import asyncio
import html
import json
import os
import shutil
import tempfile
from pathlib import Path

from fastapi import Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from safetensors import safe_open, SafetensorError

ROOT = Path("/video-loras")
MAX_BYTES = 4 * 1024**3
KEY = "video_lora:"
esc = html.escape


def catalog(db):
    with db() as conn:
        saved = {r["key"]: json.loads(r["value"]) for r in conn.execute(
            "SELECT key,value FROM settings WHERE substr(key,1,?)=?", (len(KEY), KEY))}
    items = {}
    for path in sorted(ROOT.rglob("*.safetensors")):
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(ROOT.resolve()):
            continue
        name = "ltx25/" + path.relative_to(ROOT).as_posix()
        items[name] = saved.get(KEY + name, dict(enabled=True, strength=1.0, trigger=""))
    return items


def weight(raw):
    try:
        value = float(raw)
        if 0 <= value <= 2:
            return value
    except (ValueError, TypeError):
        pass
    raise ValueError("Choose a LoRA strength from 0 to 2.")


def selection(items, form):
    selected, triggers = [], []
    for name in form.getlist("lora"):
        if not name:
            continue
        if not items.get(name, {}).get("enabled") or any(n == name for n, _ in selected):
            raise ValueError("Video LoRA unavailable or repeated. Refresh the page.")
        item = items[name]
        value = weight(form.get("weight:" + name, form.get("strength", item["strength"])))
        if value:
            selected.append((name, value))
            trigger = item["trigger"]
            if trigger and trigger not in triggers:
                triggers.append(trigger)
    return selected, triggers


def with_triggers(prompt, triggers):
    return ", ".join([prompt, *(t for t in triggers if t.casefold() not in prompt.casefold())])


def slider(name, value):
    return (f'<input type="number" aria-label="Strength" name="{esc(name)}" '
            f'min="0" max="2" step="any" value="{value}" required>')


def controls(items):
    rows = []
    for name, cfg in items.items():
        if cfg["enabled"]:
            rows.append(f"""<div style="display:grid;grid-template-columns:1fr 6em;gap:1em;align-items:center">
<label style="overflow-wrap:anywhere"><input type="checkbox" style="width:auto" name="lora" value="{esc(name)}">
{esc(name[6:])}<br><small>{esc(cfg['trigger'])}</small></label>
{slider('weight:' + name, cfg['strength'])}</div>""")
    if not rows:
        return ""
    return ('<fieldset><legend>Video LoRAs · strength 0–2</legend>'
            '<small>Combine adapters by checking several. Trigger words are added automatically.</small>'
            + "".join(rows) + '</fieldset>')


def validate_file(path):
    try:
        with safe_open(str(path), framework="np") as tensors:
            keys = set(tensors.keys())
            for key in keys:
                for down, up in (("lora_down.weight", "lora_up.weight"), ("lora_A.weight", "lora_B.weight")):
                    if key.endswith(down) and key[:-len(down)] + up in keys:
                        return
    except SafetensorError:
        pass
    raise ValueError("Expected a valid safetensors LoRA with paired down/up or A/B weights.")


async def upload(request, filename):
    if (not filename.endswith(".safetensors") or filename.startswith(".")
            or any(c in filename for c in "/\\\x00") or len(filename.encode()) > 240):
        raise ValueError("Choose a .safetensors file without a directory.")
    dest = ROOT / filename
    if dest.exists():
        raise ValueError("A file with this name already exists.")
    limit = min(MAX_BYTES, shutil.disk_usage(ROOT).free - 2 * 1024**3)
    if int(request.headers.get("content-length", 0)) > limit:
        raise ValueError("File exceeds 4 GiB or available storage.")
    # Publish only a complete file. Hard linking also prevents concurrent overwrites.
    with tempfile.NamedTemporaryFile(dir=ROOT, suffix=".part", delete=False) as out:
        path = Path(out.name)
        try:
            async for chunk in request.stream():
                if out.tell() + len(chunk) > limit:
                    raise ValueError("File exceeds 4 GiB or available storage.")
                await asyncio.to_thread(out.write, chunk)
            out.close()
            await asyncio.to_thread(validate_file, path)
            path.chmod(0o644)
            if os.name == "nt":
                path.rename(dest)  # Windows rename rejects an existing destination.
            else:
                os.link(path, dest)
        finally:
            out.close()
            path.unlink(missing_ok=True)


def install(app, db, current_user, csrf, verify_csrf, set_setting, page):
    route = "/admin/video-loras"

    @app.api_route(route, methods=["GET", "POST"])
    async def manage(request: Request):
        user = current_user(request)
        if not user or not user["is_admin"]:
            return PlainTextResponse("Administrator access required.", 403)
        if request.method == "POST":
            try:
                if "upload" in request.query_params:
                    token = request.headers.get("x-csrf-token")
                    if not token:
                        return PlainTextResponse("Missing CSRF token.", 403)
                    verify_csrf(request, token)
                    await upload(request, request.query_params["upload"])
                    return PlainTextResponse("Uploaded.")
                form = await request.form()
                if not form.get("csrf_token"):
                    return PlainTextResponse("Missing CSRF token.", 403)
                verify_csrf(request, form["csrf_token"])
                name = form.get("filename")
                trigger = form.get("trigger", "").strip()
                if name not in catalog(db) or len(trigger) > 250:
                    raise ValueError("Unknown file or trigger longer than 250 characters.")
                cfg = dict(enabled="enabled" in form, trigger=trigger, strength=weight(form.get("strength")))
                set_setting(KEY + name, json.dumps(cfg))
                return RedirectResponse(route + "?saved=1", 303)
            except ValueError as exc:
                return PlainTextResponse(str(exc), 400)
            except OSError:
                return PlainTextResponse("Could not save file. Check storage and file name.", 409)
        token = csrf(request)
        body = f"""<section class="card"><h2>Video LoRAs</h2>
<p>Use trusted LTX-2.5 Distilled adapters only. Uploads are available to all users immediately.
Maximum 4 GiB per file. Refresh to discover files added on the server.</p>
<form id="adapter"><input type="file" accept=".safetensors" required>
<button>Upload LoRA</button> <output role="status"></output></form></section>
<script>
document.querySelector('#adapter').onsubmit = async function(e) {{
 e.preventDefault();
 const file=this.querySelector('input').files[0], msg=this.querySelector('output');
 this.querySelector('button').disabled=true;
 msg.textContent='Uploading…';
 try {{
  const response=await fetch('{route}?upload='+encodeURIComponent(file.name),
    {{method:'POST', headers:{{'X-CSRF-Token':'{token}'}},body:file}});
  if(response.ok) location.href='{route}?saved=1';
  else msg.textContent=await response.text();
 }} catch {{ msg.textContent='Upload failed.'; }}
 finally {{this.querySelector('button').disabled=false;}}
}};
</script>"""
        items = catalog(db)
        if not items:
            body += '<p>No video LoRAs installed.</p>'
        for name, cfg in items.items():
            body += f"""<form method="post" action="{route}" class="card">
<h3 style="overflow-wrap:anywhere">{esc(name[6:])}</h3>
<input type="hidden" name="csrf_token" value="{token}">
<input type="hidden" name="filename" value="{esc(name)}">
<label><input type="checkbox" style="width:auto" name="enabled" {'checked' if cfg['enabled'] else ''}> Available for videos</label>
<label>Default strength (0–2){slider('strength', cfg['strength'])}</label>
<label>Trigger words appended to the prompt<input name="trigger" maxlength="250" value="{esc(cfg['trigger'])}"></label>
<button>Save settings</button></form>"""
        return page("Video LoRAs", body, user, notice="Saved." if "saved" in request.query_params else "", csrf_token=token)
