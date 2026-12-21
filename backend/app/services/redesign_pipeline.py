import base64
import os
from pathlib import Path
import uuid
import logging
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Literal
import time

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy.orm import Session
from app.database import release_read_tx
from app.models.gallery import GalleryImage
from app.models.publish_jobs import PublishJob
from app.models.target_fanpages import TargetFanpage
from app.models.posts import Post
from app.models.radar import RadarStoryDecision

from app.services.ig_content_classifier import analyze_ig_post, is_f1_niche, PostAnalysis
from app.services.f1_drivers import get_driver
from app.services.visual_sourcing import PhotoPlan, _is_person_subject, plan_photos, decision_photo_keys
from app.services.layout_chooser import choose_layout
from app.services.visual_engine import (
    GenerationRequest, generate_ex, GenerationResult, NoAllowedEngine, VisualEngineError,
    build_inset_prompt, build_solo_prompt, build_action_prompt, build_team_radio_prompt, build_whatif_inset_prompt
)
from app.services.visual_qa import check_generated, radio_text_matches
from app.services.identity_check import check_identity, IdentityResult
from app.services.design_images import _vision_chat, _vision_datauri
from app.services.upscaler import upscale_image_bytes
from app.services.brand_look import brand_look
from app.services.card_layout import fit_text, logo_fields
from app.services import photo_usage
from app.services.qa_toggles import qa_enabled
from app.services.local_layout import adapters as local_layout_adapters, service as local_layout_service
from app.services.local_layout.echo import is_upload_echo
from app.services.local_layout.types import LocalEdit, LocalLayoutError, is_source_circle


def _radio_ocr_ok(image_bytes: bytes, expected_header: tuple, expected_lines: tuple) -> tuple[bool, str]:
    """Same OCR prompt as visual_qa.check_generated; OCR error = fail (fail closed)."""
    try:
        ocr_content = [
            {"type": "text", "text": "Transcribe ALL text visible in this image exactly as written. Pay attention to quotes, punctuation, and capitalisation."},
            {"type": "image_url", "image_url": {"url": _vision_datauri(image_bytes)}},
        ]
        ocr_text = _vision_chat(ocr_content, max_tokens=800, temperature=0, context="visual_qa_ocr")
        mismatch = radio_text_matches(ocr_text, expected_header, expected_lines)
        if mismatch is None:
            return (True, "")
        return (False, mismatch)
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        return (False, f"ocr error: {type(exc).__name__}")


logger = logging.getLogger(__name__)

@dataclass(frozen=True)
class RedesignResult:
    ok: bool
    layout: str
    image_path: str | None
    image_url: str | None
    final_text_rendered_by: Literal['ai', 'template']
    notes: list[str]
    problems: list[str]
    content_type: str | None
    mood: str = 'neutral'   # from PostAnalysis.mood; used in run.json / SUMMARY
    engine: str | None = None       # "chatgpt" | "codex" | "codex_fallback"; None when no AI image was used
    engine_note: str = ""           # short reason shown as a tooltip, e.g. "ChatGPT rejected by face check (sface 0.19 < 0.25)"
    engine_unavailable: bool = False

_VISUAL_REFS_DIR = Path(__file__).resolve().parent.parent / "assets" / "visual_refs"

_REUSE_FORMAT = "ig_redesign"


def _sport_for(is_f1: bool, niche: str) -> str:
    return "Formula 1" if is_f1 else ("MotoGP" if "motogp" in niche.lower() else ("UFC" if "ufc" in niche.lower() else niche))


def _reuse_key(db, *, post: Post, fanpage: TargetFanpage, job: PublishJob | None,
               analysis: PostAnalysis, sport: str) -> dict | None:
    """Edit-once key of this IG redesign, or None (preview, no IG post id, lookup error).

    The AI image carries no title (the template adds it), so the same post gives the same image
    when the per-source prompt, the content type and the sport in the AI prompt are equal.
    """
    from app.services import ai_image_reuse

    if not isinstance(getattr(job, "id", None), int):
        return None
    source_key = ai_image_reuse.ig_source_key(post)
    if not source_key:
        return None
    owner_prompt = ""
    try:
        ig_source_id = getattr(post, "ig_source_id", None)
        if ig_source_id is not None:
            from app.models.fanpage_sources import FanpageSource

            link = db.query(FanpageSource).filter_by(fanpage_id=fanpage.id, ig_source_id=ig_source_id).first()
            prompt = getattr(link, "chatgpt_edit_prompt", None)
            owner_prompt = prompt.strip() if isinstance(prompt, str) else ""
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning("IG redesign job=%s: no reuse key (%s)", job.id, exc)
        return None
    content_type = analysis.type if isinstance(analysis.type, str) else ""
    prompt_text = "\n".join((owner_prompt, f"type:{content_type}", f"sport:{sport}"))
    fmt_key = local_layout_service.configured_format_key(db, fanpage)
    format_key = f"{_REUSE_FORMAT}:{fmt_key}" if fmt_key else _REUSE_FORMAT
    return {"source_key": source_key, "format_key": format_key, "prompt_text": prompt_text}


def _redesign_from_sibling(db, *, post: Post, fanpage: TargetFanpage, job: PublishJob,
                           decision: RadarStoryDecision | None, analysis: PostAnalysis, niche: str,
                           reuse_key: dict, notes: list, problems: list) -> RedesignResult | None:
    """Compose this job's card over a sibling's raw AI image. None = render normally."""
    from app.services import ai_image_reuse

    reusable = ai_image_reuse.find_reusable(db, job, qa_required=qa_enabled(fanpage, "ig"), **reuse_key)
    if reusable is None:
        return None
    layout = reusable.record.get("layout") or "solo"
    try:
        own_path = ai_image_reuse.copy_reused(reusable.path, job)
        raw_bytes = Path(own_path).read_bytes()
    except OSError as exc:
        logger.warning("IG redesign job=%s could not reuse job %s image: %s", job.id, reusable.job_id, exc)
        return None
    notes.append(f"reused AI image from job {reusable.job_id}")
    final_text_rendered_by = 'ai' if layout == 'team_radio' else 'template'
    saved = _finish_card(db, fanpage=fanpage, job=job, decision=decision, analysis=analysis,
                         layout=layout, gen_bytes=raw_bytes, niche=niche, problems=problems)
    if saved is None:
        Path(own_path).unlink(missing_ok=True)
        return RedesignResult(ok=False, layout=layout, image_path=None, image_url=None, final_text_rendered_by=final_text_rendered_by, notes=notes, problems=problems, content_type=analysis.type, mood=analysis.mood)
    save_path, url = saved
    engine = reusable.record.get("engine")
    local_meta = reusable.record.get("local_layout")
    if isinstance(local_meta, dict) and isinstance(local_meta.get("format"), str):
        local_layout_service.record_job_analysis(job, local_meta)
        engine_note = local_layout_service.append_note(
            ai_image_reuse.reused_note(None, reusable.job_id),
            local_layout_service.note_from_meta(local_meta),
        ) or ""
    else:
        local_layout_service.clear_job_analysis(job)
        engine_note = ai_image_reuse.reused_note(None, reusable.job_id)
    ai_image_reuse.remember(
        job, own_path, engine=engine, qa_checked=bool(reusable.record.get("qa_checked")),
        layout=layout, reused_from=reusable,
        **({"local_layout": local_meta} if isinstance(local_meta, dict) and isinstance(local_meta.get("format"), str) else {}),
        **reuse_key,
    )
    logger.info("IG redesign job=%s reused the AI image of job %s", job.id, reusable.job_id)
    return RedesignResult(
        ok=True, layout=layout, image_path=save_path, image_url=url,
        final_text_rendered_by=final_text_rendered_by, notes=notes, problems=problems,
        content_type=analysis.type, mood=analysis.mood, engine=engine,
        engine_note=engine_note,
    )


def _remember_raw(db, *, fanpage: TargetFanpage, job: PublishJob, raw_bytes: bytes, reuse_key: dict,
                  engine: str | None, qa_checked: bool, layout: str, local_layout: dict | None = None) -> None:
    """Keep the raw AI image (no title) so sibling fanpages can reuse it; only when siblings exist."""
    from app.services import ai_image_reuse

    if not raw_bytes or not ai_image_reuse.has_siblings(db, fanpage.id):
        return
    try:
        path = ai_image_reuse.save_ai_image(job, raw_bytes)
    except OSError as exc:
        logger.warning("IG redesign job=%s could not keep the AI image for reuse: %s", job.id, exc)
        return
    ai_image_reuse.remember(
        job, path, engine=engine, qa_checked=qa_checked, layout=layout,
        **({"local_layout": local_layout} if isinstance(local_layout, dict) else {}),
        **reuse_key,
    )


def _finish_card(db, *, fanpage: TargetFanpage, job: PublishJob | None, decision: RadarStoryDecision | None,
                 analysis: PostAnalysis, layout: str, gen_bytes: bytes, niche: str,
                 problems: list) -> tuple[str, str] | None:
    """Render the AI image through the fanpage's template (non-radio), upscale and save.

    Returns (path, url), or None with the reason appended to ``problems``.
    """
    # Non-radio: render through the fanpage's own template (same as other posts).
    # template_name is NOT hardcoded — use the job's pre-resolved template_id, or
    # call resolve_template for preview (job=None) exactly as recreate_post_for_fanpage does.
    if layout != 'team_radio':
        from app.services.design_images import prepare_design_images
        from app.models.design_templates import DesignTemplate
        import httpx
        from app.config import get_settings
        from app.tasks.ig_recreate import _RENDER_TIMEOUT
        from app.services.design_images import resolve_template as _resolve_template

        if job and job.design_template_id:
            tpl = db.query(DesignTemplate).filter_by(id=job.design_template_id).first()
        else:
            # Preview path (job=None): resolve same way recreate_post_for_fanpage does.
            # team_radio→quote, other→news (mapping done before reaching here).
            tpl_ctype = "quote" if analysis.type in ("quote", "team_radio") else (
                "news" if analysis.type in ("news", "other") else analysis.type
            )
            tpl = _resolve_template(db, tpl_ctype, fanpage=fanpage)

        if not tpl or not tpl.template_json:
            problems.append(
                f"No template for fanpage '{fanpage.name}' / type '{analysis.type}' "
                "(set default_quote_template_id or default_news_template_id on the fanpage)"
            )
            return None

        b64 = base64.b64encode(gen_bytes).decode()
        image_src = f"data:image/png;base64,{b64}"

        from app.tasks.design_renderer import clean_title_for_render, clear_template_text_objects
        d_title = job.design_title if job else analysis.moment_summary
        d_title = clean_title_for_render(d_title)

        if analysis.type in ("quote", "news", "team_radio") and not d_title:
            err = "empty design_title"
            if job:
                job.last_error = err
                db.commit()
            if decision:
                decision.preview_status = "failed"
                db.commit()
            problems.append(err)
            return None

        d_subtitle = job.design_subtitle if job else ""
        d_caption = job.design_caption if job else ""

        template_json, image_srcs = prepare_design_images(
            db, tpl.template_json, tpl.canvas_width,
            d_title or "", niche, image_src, expand=False,
            smart=False,  # AI-made image: one full-width picture, never a split or an added inset
        )

        # Zero baked sample text so the renderer fills from title/subtitle/caption.
        # No colour/icon override — fanpage templates render exactly as configured.
        template_json = fit_text(clear_template_text_objects(template_json), d_title)

        from app.services.design_images import watermark_datauri, focus_points_for, _safe_face_cy_ceiling
        settings = get_settings()
        logo = watermark_datauri(fanpage)
        try:
            resp = httpx.post(
                f"{settings.renderer_url.rstrip('/')}/render",
                json={
                    "template_json": template_json,
                    "width": tpl.canvas_width,
                    "height": tpl.canvas_height,
                    "title": d_title,
                    "subtitle": d_subtitle,
                    "caption": d_caption,
                    "watermark": fanpage.watermark_text or "",
                    "watermark_image": logo,
                    **logo_fields(fanpage, image_srcs, tpl.canvas_width, tpl.canvas_height, logo),
                    "image_srcs": image_srcs,
                    "focus_points": focus_points_for(
                        image_srcs,
                        safe_cy_ceiling=_safe_face_cy_ceiling(template_json, tpl.canvas_height),
                        keep_top=True,
                    ),
                    "scale": settings.design_render_scale,
                    "accent": fanpage.accent_color,
                    "look": brand_look(fanpage, template_json),
                },
                timeout=_RENDER_TIMEOUT,
            )
            resp.raise_for_status()
            gen_bytes = resp.content
        except Exception as e:
            problems.append(f"Renderer error: {str(e)}")
            return None

    # 7. Upscale
    gen_bytes = upscale_image_bytes(gen_bytes, target_edge=2700)

    # Save
    import hashlib
    h = hashlib.md5(gen_bytes).hexdigest()[:8]
    fname = f"redesign_{uuid.uuid4().hex[:8]}_{h}.png"
    from app.config import get_settings
    settings = get_settings()

    designs_dir = Path(settings.storage_base_path) / "designs"
    os.makedirs(designs_dir, exist_ok=True)
    save_path = str(designs_dir / fname)
    with open(save_path, "wb") as f:
        f.write(gen_bytes)

    url = f"{settings.storage_base_url.rstrip('/')}/designs/{fname}"
    return save_path, url


_LOCAL_LAYOUTS = frozenset({"inset", "inset2", "solo", "action"})


def _may_rescue_hero(db: Session, analysis: PostAnalysis, layout: str, ll_active: bool) -> bool:
    """No hero photo in the plan: can the local layout still look for verified photos of the main person?"""
    if not ll_active or layout not in _LOCAL_LAYOUTS:
        return False
    return any(_is_person_subject(db, analysis, name) for name in (analysis.main_subject, analysis.speaker))


def _no_hero_result(analysis: PostAnalysis, layout: str, notes: list, problems: list) -> RedesignResult:
    problems.append("No hero photo found")
    return RedesignResult(ok=False, layout=layout, image_path=None, image_url=None, final_text_rendered_by='template', notes=notes, problems=problems, content_type=analysis.type, mood=analysis.mood)


def _used_photo_keys(db: Session, plan: PhotoPlan, local_edit: LocalEdit | None) -> list[str]:
    """Canonical D15 keys: local path + source URL of every gallery/jina photo (the exclusion readers match on these).

    A local edit records only the photos it was really composed from. Source-post crops are temp files and are
    never reused, so they are not recorded.
    """
    picks = [p for p in [plan.hero, plan.inset] + list(plan.extra) if p and p.source != 'source_post']
    if local_edit is None:
        pairs = [(p.path, p.url) for p in picks]
    else:
        pairs = []
        for photo in (local_edit.main, local_edit.second):
            if photo is None:
                continue
            row = db.get(GalleryImage, photo.gallery_image_id) if photo.gallery_image_id else None
            url = row.source_image_url if row is not None else next((p.url for p in picks if p.path == photo.path), None)
            pairs.append((photo.path, url))
    return list(dict.fromkeys(k for pair in pairs for k in pair if isinstance(k, str) and k))


def _inset_qa_modes(local_edit: LocalEdit) -> list[str]:
    """Use scene QA for source-circle insets and person-identity QA for all other insets (owner 2026-12-21, job 28367)."""
    if local_edit.kind == "inset" and local_edit.second is not None:
        return ["scene"] if is_source_circle(local_edit.second.path) else ["real"]
    return []


def redesign_card(
    db: Session,
    *,
    post: Post,
    fanpage: TargetFanpage,
    job: PublishJob | None,
    decision: RadarStoryDecision | None = None,
    pre_analysis: PostAnalysis | None = None,
) -> RedesignResult:
    notes = []
    problems = []
    start_time = time.time()
    plan = None

    source_image_path = post.image_local_paths[0] if post.image_local_paths else None
    if not source_image_path:
        return RedesignResult(ok=False, layout='solo', image_path=None, image_url=None, final_text_rendered_by='template', notes=notes, problems=["No source image"], content_type=None)

    with open(source_image_path, "rb") as f:
        source_image_bytes = f.read()

    niches = local_layout_adapters.fanpage_niches(db, fanpage)
    niche = (niches[0] if niches else "") or "general"
    is_f1 = is_f1_niche(niches)
    sport = _sport_for(is_f1, niche)
    ll_active = local_layout_service.local_layout_format(db, fanpage, sport) is not None

    try:
        if pre_analysis is not None:
            analysis = pre_analysis
            notes.append(f"Reused pre-analysis: {analysis.type}")
        else:
            if ll_active:
                local_layout_service.commit_pending(db)
                release_read_tx(db)
            analysis = analyze_ig_post(
                source_image_bytes, 
                post.original_caption or "", 
                niche=niche, 
                allow_team_radio=is_f1
            )
            notes.append(f"Classified as {analysis.type}")

        # Edit once: a sibling fanpage (brand / group lane / same profile) already made the
        # AI image for this IG post with the same prompt; copy it and skip the engine.
        reuse_key = _reuse_key(db, post=post, fanpage=fanpage, job=job, analysis=analysis,
                               sport=sport)
        if reuse_key:
            reused = _redesign_from_sibling(db, post=post, fanpage=fanpage, job=job, decision=decision,
                                            analysis=analysis, niche=niche, reuse_key=reuse_key,
                                            notes=notes, problems=problems)
            if reused is not None:
                return reused

        # 2. Plan photos and choose layout
        hero_label = "action" if analysis.type == "news" and analysis.secondary_kind == "none" else "face"
        provisional_layout = choose_layout(
            analysis, 
            is_f1=is_f1, 
            hero_label=hero_label, 
            has_inset_photo=True,
            inset_is_distinct=True,
        ).layout

        exclude_keys = set()
        if decision and decision.story_id:
            exclude_keys = decision_photo_keys(db, decision.story_id, fanpage.id)

        if ll_active:
            local_layout_service.commit_pending(db)
            release_read_tx(db)
        plan = plan_photos(
            db, 
            analysis, 
            layout=provisional_layout, 
            niche=niche, 
            source_image_path=source_image_path, 
            exclude_keys=exclude_keys
        )
        notes.extend(plan.notes)

        valid_inset_count = 1
        if hasattr(plan, 'insets'):
            valid_inset_count = len([i for i in plan.insets if i.mode in ('real', 'asset', 'imagined')])
            
        layout = choose_layout(
            analysis,
            is_f1=is_f1,
            hero_label=hero_label,
            has_inset_photo=(plan.inset is not None),
            inset_is_distinct=plan.inset_is_distinct,
            valid_inset_count=valid_inset_count,
        ).layout
        notes.append(f"Final layout: {layout}")

        rescue_hero = not plan.hero
        if rescue_hero and not _may_rescue_hero(db, analysis, layout, ll_active):
            return _no_hero_result(analysis, layout, notes, problems)

        # 3. Team radio
        driver = None
        if layout == 'team_radio':
            speaker = analysis.speaker or analysis.main_subject
            driver = get_driver(db, speaker)
            if not driver:
                notes.append(f"No driver found for '{speaker}', falling back to quote")
                layout = 'inset' if plan.inset else 'solo'

        sport = _sport_for(is_f1, niche)
        if not rescue_hero:
            from app.services.visual_style import choose_accent, choose_treatment
            raw_accent, text_safe_accent, accent_formatted = choose_accent(analysis.main_subject, is_f1, db, fanpage)
            treatment = choose_treatment(analysis.type, analysis.mood, analysis.weather)

            notes.append(f"Style: {treatment} with {accent_formatted}")

        # 4. Build GenerationRequest
        prompt = ""
        refs = []
        
        if rescue_hero:
            pass  # no hero photo to describe: only the local edit below can supply prompt and refs
        elif layout == 'team_radio' and driver:
            if not plan.extra or len(plan.extra) < 1:
                problems.append("No car photo found for team radio")
                return RedesignResult(ok=False, layout=layout, image_path=None, image_url=None, final_text_rendered_by='template', notes=notes, problems=problems, content_type=analysis.type, mood=analysis.mood)
                
            # Order must match build_team_radio_prompt's text: image 1 face,
            # image 2 car, image 3 Hadjar style, image 4 radio format, image 5 second car.
            refs.append(plan.hero.path)
            refs.append(plan.extra[0].path)
            refs.append(str(_VISUAL_REFS_DIR / "style_hadjar.png"))
            refs.append(str(_VISUAL_REFS_DIR / "style_radio_format.png"))
            second_car_desc = None
            if len(plan.extra) > 1:
                refs.append(plan.extra[1].path)
                second_car_desc = analysis.secondary
                
            driver_name = driver.full_name or driver.surname
            prompt = build_team_radio_prompt(
                name=driver_name,
                number=str(driver.number),
                colour=driver.team_colour,
                logo_desc=f"{driver.team_name} logo",
                team=driver.team_name,
                person_desc=analysis.main_subject,
                lines=list(analysis.radio_lines),
                context=analysis.moment_summary,
                weather=analysis.weather,
                second_car_desc=second_car_desc
            )
        elif layout in ('inset', 'inset2'):
            scenario = getattr(analysis, 'scenario', 'none')
            target = getattr(analysis, 'target_team', '').strip()
            
            # The what-if circle repeats the main person in the new team's kit: only when the source itself
            # repeats him in its circle (owner 2026-12-18). Otherwise the circle needs another real subject.
            whatif = (
                scenario in ('transfer', 'rumor', 'hypothetical') and bool(target)
                and local_layout_adapters.source_repeats_main(db, fanpage, analysis, post, source_image_bytes, sport)
            )
            if scenario in ('transfer', 'rumor', 'hypothetical') and target and not whatif:
                notes.append("What-if circle skipped: the source does not repeat the main person")
            if whatif:
                target_team = getattr(analysis, 'target_team', '').strip()
                notes.append(f"What-if scenario: {analysis.scenario} to {target_team}")
                team_color = "the team's primary color"
                team_logo = target_team
                if is_f1:
                    from app.models.f1_drivers import F1Driver
                    dr = db.query(F1Driver).filter(F1Driver.team_name.ilike(f"%{target_team}%")).first()
                    if dr:
                        team_color = dr.team_colour
                        if dr.team_logo_path:
                            team_logo = f"{target_team} logo"
                            
                alt_path = None
                kit_path = None
                for ex in plan.extra:
                    if "Alt pick:" in ex.reason or "same person" in ex.reason:
                        alt_path = ex.path
                    elif "Kit pick:" in ex.reason or "found" in ex.reason:
                        kit_path = ex.path
                        
                prompt, built_refs = build_whatif_inset_prompt(
                    hero_desc=analysis.main_subject,
                    target_team=target_team,
                    target_team_color=team_color,
                    target_team_logo_desc=team_logo,
                    accent=accent_formatted,
                    hero_path=plan.hero.path,
                    alt_path=alt_path,
                    kit_path=kit_path,
                    sport=sport,
                    treatment=treatment
                )
                refs = built_refs
            else:
                inset_args = []
                for inst in plan.insets:
                    if inst.mode in ('real', 'asset', 'imagined'):
                        inset_args.append({
                            'mode': inst.mode,
                            'desc': inst.context_desc,
                            'path': inst.pick.path if inst.pick else None
                        })
                
                prompt, built_refs = build_inset_prompt(
                    hero_desc=analysis.main_subject,
                    insets=inset_args,
                    purpose=analysis.type,
                    accent=accent_formatted,
                    hero_path=plan.hero.path,
                    sport=sport,
                    treatment=treatment
                )
                refs = built_refs
        elif layout == 'solo':
            refs.append(plan.hero.path)
            prompt = build_solo_prompt(
                    hero_desc=analysis.main_subject,
                    purpose=analysis.type,
                    accent=accent_formatted,
                    sport=sport,
                    treatment=treatment
                )
        elif layout == 'action':
            refs.append(plan.hero.path)
            prompt = build_action_prompt(
                subject_desc=analysis.main_subject,
                purpose=analysis.type,
                accent=accent_formatted,
                sport=sport,
                treatment=treatment
            )
        else:
            refs.append(plan.hero.path)
            prompt = build_solo_prompt(
                hero_desc=analysis.main_subject,
                purpose=analysis.type,
                accent=accent_formatted,
                sport=sport,
                treatment=treatment
            )

        # 5. QA prep (expected lines/header computed before generate)
        expected_lines = ()
        expected_header = ()
        if layout == 'team_radio' and driver:
            expected_lines = tuple(t for who, t in analysis.radio_lines)
            expected_header = (driver_name.upper(), f"#{driver.number}")

        req = GenerationRequest(
            layout=layout,
            refs=tuple(refs),
            prompt=prompt
        )
        local_layout_service.clear_job_analysis(job)
        if ll_active:
            local_layout_service.commit_pending(db)
            release_read_tx(db)
        local_bundle = local_layout_adapters.prepare_ig_redesign_edit(
            db, fanpage, job, post, analysis, plan, layout, source_image_bytes, sport,
            used_photo_keys=exclude_keys,
        )
        if rescue_hero and local_bundle is None:
            return _no_hero_result(analysis, layout, notes, problems)
        local_edit, local_decision, local_fmt = local_bundle if local_bundle is not None else (None, None, None)
        if local_edit is not None:
            req = replace(req, refs=local_edit.refs, prompt=local_edit.prompt, size=local_edit.size)

        try:
            try:
                res = generate_ex(db, req, timeout=300, fanpage_id=fanpage.id)
            except VisualEngineError as e:
                problems.append(f"VisualEngineError: {str(e)}")
                return RedesignResult(
                    ok=False, layout=layout, image_path=None, image_url=None, final_text_rendered_by='template',
                    notes=notes, problems=problems, content_type=analysis.type, mood=analysis.mood,
                    engine_unavailable=isinstance(e, NoAllowedEngine),
                )
            # VisualEngineDeferred is NOT caught here on purpose: render_ig_recreate defers the job (night).

            if is_upload_echo(res.image, req.refs):
                notes.append("engine returned an uploaded image")
                problems.append("engine: returned an uploaded image")
                return RedesignResult(
                    ok=False, layout=layout, image_path=None, image_url=None, final_text_rendered_by='template',
                    notes=notes, problems=problems, content_type=analysis.type, mood=analysis.mood,
                )
            if local_edit is not None and local_fmt is not None:
                try:
                    gen_bytes = local_layout_service.finalize(res.image, local_edit, local_fmt)
                except LocalLayoutError as exc:
                    notes.append(f"local_layout finalize failed: {exc}")
                    problems.append(str(exc))
                    return RedesignResult(
                        ok=False, layout=layout, image_path=None, image_url=None, final_text_rendered_by='template',
                        notes=notes, problems=problems, content_type=analysis.type, mood=analysis.mood,
                    )
            else:
                gen_bytes = res.image
        finally:
            local_layout_service.cleanup(local_edit)

        skip_full_qa = False
        gptcli_rejected = False
        gptcli_reject_note = ""
        qa_on = qa_enabled(fanpage, "ig")
        if not qa_on:
            notes.append("qa off for this brand")
            skip_full_qa = True

        if res.engine == "gptcli":
            if qa_on and local_edit is not None and local_edit.kind == "single_vehicle":
                identity_passed = True
                identity_reason = "vehicle only"
            elif qa_on:
                hero_ref_bytes = None
                hero_ref_path = local_edit.main.path if local_edit is not None else (refs[0] if refs else None)
                if hero_ref_path:
                    try:
                        with open(hero_ref_path, "rb") as fh:
                            hero_ref_bytes = fh.read()
                    except Exception:
                        hero_ref_bytes = None
                if hero_ref_bytes is not None:
                    id_subject = (
                        (local_decision.main if local_decision else None)
                        or analysis.main_subject
                    )
                    idr = check_identity(hero_ref_bytes, gen_bytes, subject=id_subject, context="ig", fanpage_id=fanpage.id)
                else:
                    idr = IdentityResult(passed=False, sface=None, gemini="skipped", reason="failed reading hero ref")
                identity_passed = idr.passed
                identity_reason = idr.reason
            else:
                identity_passed = True
                identity_reason = "qa off"
            radio_ok, radio_note = (True, "") if layout != "team_radio" else _radio_ocr_ok(gen_bytes, expected_header, expected_lines)
            if identity_passed and radio_ok:
                notes.append(f"engine=gptcli; identity ok ({identity_reason})")
                skip_full_qa = True
            else:
                gptcli_rejected = True
                gptcli_reject_note = (f"ChatGPT rejected: {identity_reason}" + (f"; {radio_note}" if radio_note else ""))[:200]
                notes.append(f"engine=gptcli rejected: {identity_reason}; {radio_note}".strip("; "))
                if not identity_passed:
                    problems.append("identity")
                if not radio_ok:
                    problems.append(f"radio_text_mismatch:{radio_note}" if radio_note else "radio_text_mismatch")
                return RedesignResult(ok=False, layout=layout, image_path=None, image_url=None, final_text_rendered_by='template', notes=notes, problems=problems, content_type=analysis.type, mood=analysis.mood)
        if res.engine == "9router":
            notes.append("engine=9router")

        if res.engine == "gptcli":
            engine_label = "chatgpt"
            engine_note = ""
        elif res.engine == "9router" and gptcli_rejected:
            engine_label = "codex_fallback"
            engine_note = gptcli_reject_note
        elif res.engine == "9router" and res.meta.get("fallback_from") == "gptcli":
            engine_label = "codex_fallback"
            engine_note = f"ChatGPT {res.meta.get('reason')} → Codex"
        elif res.engine == "9router":
            engine_label = "codex"
            engine_note = ""
        else:
            engine_label = None
            engine_note = ""

        # 5. QA
        if not skip_full_qa:
            whatif_target_team = getattr(analysis, 'target_team', None) if getattr(analysis, 'scenario', 'none') != 'none' else None
            
            source_branding = (f"@{post.ig_source.ig_username}",) if post.ig_source else ()
            
            if local_edit is not None:
                qa_layout = "inset" if local_edit.kind == "inset" else ("solo" if local_edit.kind == "single_person" else "action")
                # Vehicle-only layouts have no person hero; skip hero identity QA while keeping branding QA.
                qa_hero_ref = None if local_edit.kind == "single_vehicle" else local_edit.main.path
                inset_ref_paths = [local_edit.second.path] if (local_edit.kind == "inset" and local_edit.second is not None) else []
                inset_modes = _inset_qa_modes(local_edit)
                whatif_target_team = None  # real photos: nobody in the circle is supposed to wear the new team's kit
            else:
                qa_layout = layout
                qa_hero_ref = refs[0]
                inset_ref_paths = []
                inset_modes = []
                if layout in ('inset', 'inset2'):
                    if whatif_target_team:
                        pass
                    else:
                        for inst in getattr(plan, 'insets', []):
                            if inst.mode in ('real', 'asset', 'imagined'):
                                if inst.pick and inst.pick.path:
                                    inset_ref_paths.append(inst.pick.path)
                                inset_modes.append(inst.mode)
                            
            qa_res = check_generated(
                gen_bytes,
                layout=qa_layout,
                hero_ref_path=qa_hero_ref,
                inset_ref_paths=tuple(inset_ref_paths),
                inset_modes=tuple(inset_modes),
                expected_lines=expected_lines,
                expected_header=expected_header,
                whatif_target_team=whatif_target_team,
                source_branding=source_branding
            )

            if not qa_res.passed:
                notes.append("QA failed; no retry (single-call mode)")
                problems.extend(qa_res.problems)
                return RedesignResult(ok=False, layout=layout, image_path=None, image_url=None, final_text_rendered_by='template', notes=notes, problems=problems, content_type=analysis.type, mood=analysis.mood)

        # 6. Non-radio: render through the fanpage's own template (same as other posts).
        final_text_rendered_by = 'ai' if layout == 'team_radio' else 'template'
        saved = _finish_card(db, fanpage=fanpage, job=job, decision=decision, analysis=analysis,
                             layout=layout, gen_bytes=gen_bytes, niche=niche, problems=problems)
        if saved is None:
            return RedesignResult(ok=False, layout=layout, image_path=None, image_url=None, final_text_rendered_by=final_text_rendered_by, notes=notes, problems=problems, content_type=analysis.type, mood=analysis.mood)
        save_path, url = saved
        local_meta = (
            local_layout_service.metadata(local_decision, local_edit)
            if (local_edit is not None and local_decision is not None)
            else None
        )
        if local_meta is not None:
            local_layout_service.record_job_analysis(job, local_meta)
            engine_note = local_layout_service.append_note(
                engine_note, local_layout_service.note(local_decision, local_edit),
            ) or ""
        if reuse_key:
            _remember_raw(db, fanpage=fanpage, job=job, raw_bytes=gen_bytes, reuse_key=reuse_key,
                          engine=engine_label, qa_checked=qa_on, layout=layout, local_layout=local_meta)

        if local_edit is None and plan is not None:
            ref_paths = set(req.refs or ())
            picks = [
                plan.hero,
                plan.inset,
                *(getattr(inst, "pick", None) for inst in getattr(plan, "insets", ()) or ()),
                *plan.extra,
            ]
            used_gallery = [
                SimpleNamespace(gallery_image_id=p.gallery_id)
                for p in picks
                if p is not None
                and getattr(p, "source", None) != "source_post"
                and isinstance(getattr(p, "gallery_id", None), int)
                and not isinstance(getattr(p, "gallery_id", None), bool)
                and getattr(p, "path", None) in ref_paths
            ]
            photo_usage.mark_used(db, used_gallery)

        # 8. Record used_photo_key
        if decision:
            keys = _used_photo_keys(db, plan, local_edit)
            if keys:
                existing = [k for k in (decision.used_photo_key or '').split('|') if k]
                decision.used_photo_key = '|'.join(dict.fromkeys(existing + keys))

        return RedesignResult(
            ok=True,
            layout=layout,
            image_path=save_path,
            image_url=url,
            final_text_rendered_by=final_text_rendered_by,
            notes=notes,
            problems=problems,
            content_type=analysis.type,
            mood=analysis.mood,
            engine=engine_label,
            engine_note=engine_note,
        )

    finally:
        if plan:
            for p in [plan.hero, plan.inset] + list(plan.extra):
                if p and p.source == 'source_post' and p.path and os.path.exists(p.path):
                    try:
                        os.remove(p.path)
                    except OSError:
                        pass
