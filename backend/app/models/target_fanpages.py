import enum
from sqlalchemy import Column, Integer, String, Boolean, Text, DateTime, Enum, Float, JSON, func, event
from sqlalchemy.engine import Engine
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import relationship
from app.database import Base


@event.listens_for(Engine, "before_cursor_execute", retval=True)
def _ensure_sqlite_fanpage_columns(conn, cursor, statement, parameters, context, executemany):
    if statement and "INSERT INTO target_fanpages" in statement and conn.dialect.name == "sqlite":
        try:
            cursor.execute("PRAGMA table_info(target_fanpages)")
            cols = {row[1] for row in cursor.fetchall()}
            if cols and "badge_breaking_enabled" not in cols:
                cursor.execute("ALTER TABLE target_fanpages ADD COLUMN badge_breaking_enabled INTEGER NOT NULL DEFAULT 1")
            if cols and "badge_discussion_enabled" not in cols:
                cursor.execute("ALTER TABLE target_fanpages ADD COLUMN badge_discussion_enabled INTEGER NOT NULL DEFAULT 1")
            if cols and "news_badge_percent" not in cols:
                cursor.execute("ALTER TABLE target_fanpages ADD COLUMN news_badge_percent INTEGER NOT NULL DEFAULT 100")
            if cols and "image_format_key" not in cols:
                cursor.execute("ALTER TABLE target_fanpages ADD COLUMN image_format_key TEXT")
        except Exception:
            pass
    return statement, parameters


class PublishMode(str, enum.Enum):
    auto = "auto"
    manual_review = "manual_review"


class AttributionPosition(str, enum.Enum):
    caption_end = "caption_end"
    caption_start = "caption_start"


class TargetFanpage(Base):
    __tablename__ = "target_fanpages"

    id = Column(Integer, primary_key=True, index=True)

    # ── From Repliz ───────────────────────────────
    repliz_account_id = Column(String(64), unique=True, nullable=True, index=True)
    name = Column(String(256), nullable=False)
    username = Column(String(128), nullable=True)
    picture_url = Column(Text, nullable=True)
    platform_type = Column(String(32), default="facebook", nullable=False)
    is_connected = Column(Boolean, default=True, nullable=False)
    timezone = Column(String(64), nullable=False, default="Europe/London", server_default="Europe/London")
    target_country = Column(String(2), nullable=True, default="GB", server_default="GB")

    # ── Local toggles ─────────────────────────────
    is_active = Column(Boolean, default=False, nullable=False)
    publish_mode = Column(Enum(PublishMode), default=PublishMode.manual_review, nullable=False)

    # ── Publish pacing (anti-bot-detection) ───────
    # WIB hours during which this fanpage never auto-publishes (a real page
    # admin isn't scheduling posts at 3am) — null/null = no sleep window.
    # Applies across every content mode (repost/news/ig_recreate), same as
    # the daily cap below. See publisher._next_schedule_at.
    publish_sleep_start_hour = Column(Integer, nullable=True)
    publish_sleep_end_hour = Column(Integer, nullable=True)
    # Max auto-publishes per WIB calendar day — beyond this, the next slot
    # rolls to the following day instead of continuing nonstop. A page that
    # never stops posting is itself a bot signal, independent of spacing.
    publish_daily_limit = Column(Integer, default=45, nullable=False, server_default="45")
    publish_hour_weights = Column(JSON, nullable=True)

    # ── Content modes (Feature 2) ─────────────────
    mode1_ig_repost_enabled = Column(Boolean, default=True, nullable=False, server_default="true")
    mode2_news_content_enabled = Column(Boolean, default=False, nullable=False, server_default="false")
    mode2_publish_mode = Column(Enum(PublishMode), default=PublishMode.manual_review, nullable=False, server_default="manual_review")
    mode2_gallery_keywords = Column(ARRAY(String), server_default="{}", nullable=False)  # deprecated — superseded by mode2_gallery_niches
    # Gallery images eligible for this fanpage = every active GalleryKeyword
    # under these niches (e.g. ["MotoGP"]) — see design_images.niche_keywords.
    # Replaces mode2_gallery_keywords: a new keyword added under a subscribed
    # niche is picked up automatically, no per-fanpage curation needed.
    mode2_gallery_niches = Column(ARRAY(String), server_default="{}", nullable=False)
    mode2_default_template_id = Column(Integer, nullable=True)  # deprecated — superseded by default_news_template_id

    # ── Default design templates (one setting per category, shared across
    #    modes) — a "news"-category template renders both Mode 2 news_content
    #    jobs AND Mode 3 ig_recreate posts classified "news"; a "quote"-
    #    category template renders Mode 3 ig_recreate posts classified
    #    "quote". Replaces mode2_default_template_id / ig_recreate_quote_
    #    template_id / ig_recreate_news_template_id (3 fields, set in 2
    #    different UI sections, for what's conceptually the same 2 choices).
    default_quote_template_id = Column(Integer, nullable=True)  # FK to design_templates
    default_news_template_id = Column(Integer, nullable=True)   # FK to design_templates
    default_discussion_template_id = Column(Integer, nullable=True)  # FK to design_templates (Mode 4)
    accent_color = Column(String(9), nullable=True)
    template_style = Column(String(16), nullable=True)  # gp | highlight | classic
    image_format_key = Column(String(64), nullable=True)
    brand_override = Column(Boolean, default=False, nullable=False, server_default="false")
    accent_secondary_color = Column(String(9), nullable=True)
    badge_color = Column(String(9), nullable=True)
    badge_text_color = Column(String(9), nullable=True)
    quote_mark_color = Column(String(9), nullable=True)
    quote_streak = Column(Boolean, nullable=True)  # None = on

    # ── Mode 2 caption criteria (separate set from Mode 1) ──
    mode2_caption_tone = Column(String(64), default="informative", nullable=False, server_default="informative")
    mode2_caption_language = Column(String(8), default="en", nullable=False, server_default="en")
    mode2_caption_max_length = Column(Integer, default=500, nullable=False, server_default="500")
    mode2_caption_hashtag_count = Column(Integer, default=5, nullable=False, server_default="5")
    mode2_caption_cta_text = Column(String(256), default="", nullable=False, server_default="")
    mode2_caption_custom_prompt = Column(Text, default="", nullable=False, server_default="")
    mode2_title_max_chars = Column(Integer, default=80, nullable=False, server_default="80")
    # Small pill badge shown above the headline on News templates (e.g.
    # "F1 NEWS") — see design_renderer.render_design. Empty/null falls back
    # to "{first mode2_gallery_niches entry} NEWS" at render time (never
    # stored here, so an admin editing niches later doesn't leave a stale
    # baked-in string); an admin-set value here always wins over that
    # fallback. Renderer hides the badge entirely (see inject.js's "label"
    # handling) when there's neither an override nor a niche to fall back to.
    mode2_badge_text = Column(String(64), nullable=True)
    badge_breaking_enabled = Column(Boolean, default=True, nullable=False, server_default="true")
    badge_discussion_enabled = Column(Boolean, default=True, nullable=False, server_default="true")
    news_badge_percent = Column(Integer, default=100, nullable=False, server_default="100")
    mode2_source_attribution = Column(Boolean, default=True, nullable=False, server_default="true")
    # Opt-in editorial AI gate: before copywriting, 9Router web-search-fact-checks
    # the article and judges whether it's worth posting/likely engagement — a
    # rejected article gets no PublishJob for this fanpage (see
    # editorial_gate.evaluate_article, wired in news_copywriter.copywrite_article).
    mode2_editorial_gate_enabled = Column(Boolean, default=False, nullable=False, server_default="false")

    # ── Mode 3: IG content recreate ───────────────
    # Classify each scraped IG post image (9Router vision) → recreate it on a
    # per-fanpage template: quote → quote template, news → news template (title
    # AI-rewritten), other → skipped. Both use the IG image as the photo.
    ig_recreate_enabled = Column(Boolean, default=False, nullable=False, server_default="false")
    ig_recreate_quote_template_id = Column(Integer, nullable=True)  # deprecated — superseded by default_quote_template_id
    ig_recreate_news_template_id = Column(Integer, nullable=True)   # deprecated — superseded by default_news_template_id
    # Opt-in "smart" 2-photo design: AI decides 1 vs 2 people → single+inset or
    # split, picks face/action photos, face-aware crop. Off = basic single photo.
    ig_recreate_smart_layout = Column(Boolean, default=False, nullable=False, server_default="false")
    ig_recreate_split_template_id = Column(Integer, nullable=True)  # 2-person split template
    # Opt-in "expand to fill": when the photo would be hard-cropped, fill the
    # frame instead (reflect-extend for action, fit+blur for close-up faces).
    # Photos that already fit are left untouched. News + IG-recreate designs.
    design_expand = Column(Boolean, default=False, nullable=False, server_default="false")

    # ── Mode 4: Discussion / hot-take content ─────
    # AI-generated debate cards (badge + big question + athlete photo, no
    # yes/no buttons). Topics come from freshly scraped news (fact-grounded),
    # curated evergreen seeds (DiscussionTopic, opinion-only), or both. Unlike
    # Mode 2 (one card per incoming article), Mode 4 is quota-driven: the
    # scheduler creates up to discussion_daily_count cards per WIB day, spread
    # across the day (see app/tasks/discussion.py). Captions reuse the Mode 2
    # caption criteria (mode2_caption_*) to avoid a duplicate field set.
    discussion_enabled = Column(Boolean, default=False, nullable=False, server_default="false")
    discussion_publish_mode = Column(Enum(PublishMode), default=PublishMode.manual_review, nullable=False, server_default="manual_review")
    discussion_daily_count = Column(Integer, default=2, nullable=False, server_default="2")
    # "news" | "evergreen" | "both" — where the scheduler draws topics from.
    discussion_topic_mode = Column(String(16), default="both", nullable=False, server_default="both")
    # "discussion" | "hot_take" | "both" — restricts which label style the AI
    # is allowed to pick (see news_copywriter.py's discussion prompt builders).
    discussion_label_mode = Column(String(16), default="both", nullable=False, server_default="both")

    # ── Mode 5: Pinterest content ──────────────────
    # A photo is the seed instead of text: candidates are pulled from
    # Pinterest, turned into reviewable PinterestContentIdea rows (title +
    # description + a bound GalleryImage), and consumed FIFO on this
    # fanpage's own pacing (see app/tasks/pinterest.py) into a rendered
    # card. No dedicated Mode 5 template setting — it reuses the SAME
    # Quote/News template pools Mode 2/3 already have (default_quote_
    # template_id / default_news_template_id above), picking between them
    # per idea by whether the bound photo has a detected face: a face reads
    # as a quote-style portrait (badge/name treatment), no face reads as a
    # news-style scene (headline over the full photo) — see
    # render_pinterest's own face check, mirrors ig_content_classifier's
    # news/quote split for Mode 3 without needing a second AI call.
    pinterest_enabled = Column(Boolean, default=False, nullable=False, server_default="false")
    pinterest_publish_mode = Column(Enum(PublishMode), default=PublishMode.manual_review, nullable=False, server_default="manual_review")
    pinterest_daily_count = Column(Integer, default=2, nullable=False, server_default="2")
    # "curated" | "ai_keyword" | "both" — where idea candidates are pulled
    # from. On "both", ai_keyword is tried first each tick, falling back to
    # the curated PinterestSource rotation only when it yields nothing new.
    pinterest_source_mode = Column(String(16), default="both", nullable=False, server_default="both")
    # Free-text persona/angle the admin writes for this page, e.g. "You are
    # a passionate Formula 1 historian and journalist covering the 1970s-90s
    # golden era." Injected into both the AI-keyword topic pick
    # (generate_pinterest_search_keyword) and the photo description/caption
    # generation (vision_identify_pin_subject / vision_check_pin_description)
    # so every idea for this page reads in the same voice/angle — same idea
    # as caption_custom_prompt, but Mode 5 has no copywriter call to attach
    # it to, so it gets its own field threaded through the vision calls.
    pinterest_custom_prompt = Column(Text, default="", nullable=False, server_default="")
    # Hashtags appended to the Facebook post caption only (never drawn on the
    # design image) — same "N relevant hashtags" convention as
    # mode2_caption_hashtag_count, generated fresh at consume time
    # (news_copywriter.generate_pinterest_hashtags) since Mode 5 ideas carry
    # no caption field of their own to bake them into.
    pinterest_hashtag_count = Column(Integer, default=5, nullable=False, server_default="5")
    pinterest_allow_low_quality = Column(Boolean, default=False, nullable=False, server_default="false")
    # Post the Pinterest photo itself (title/description as post text), never on a card template.
    pinterest_post_direct = Column(Boolean, default=False, nullable=False, server_default="false")
    # Only used with pinterest_post_direct: one Codex edit makes the photo clearer, and the post text is a long article.
    pinterest_ai_restore = Column(Boolean, default=False, nullable=False, server_default="false")
    pinterest_long_article = Column(Boolean, default=False, nullable=False, server_default="false")
    # ChatGPT names what the photo shows; a second model has to agree.
    pinterest_chatgpt_identify = Column(Boolean, default=False, nullable=False, server_default="false")

    # ── Mode 6: Facebook photo recreate ────────────
    # Clone another Facebook page's (not this fanpage's own) `/photos`
    # gallery: new photos (dedup by fbid) are classified via vision into
    # news/discussion/other (other = skipped) and rebuilt on the fanpage's
    # news/discussion template pools using the SAME photo — no fresh search,
    # unlike Mode 2. No like-count/growth gate in this version — "new to
    # us" is the only filter (see app/tasks/facebook_photo.py). Reuses
    # default_news_template_id / default_discussion_template_id above.
    facebook_photo_enabled = Column(Boolean, default=False, nullable=False, server_default="false")
    facebook_photo_publish_mode = Column(Enum(PublishMode), default=PublishMode.manual_review, nullable=False, server_default="manual_review")
    facebook_photo_daily_count = Column(Integer, default=2, nullable=False, server_default="2")
    # Optional: only take source posts actually ABOUT this topic (free text,
    # e.g. "Formula 1 and motorsport only") — judged in the same vision call
    # that reads each photo. Empty = any topic (for fanpages with no single
    # niche). Off-topic photos are recorded as seen, never re-checked.
    facebook_photo_topic_filter = Column(Text, nullable=True)

    # ── Mode 7: YouTube clips ──────────────────────
    # Long YouTube videos (channel / playlist / single link) → AI-picked
    # highlights → 9:16 clips (per-shot face-track or blur-fit) → Reels. See
    # app/tasks/yt_clip.py. Captions/watermark are per-fanpage toggles.
    yt_clip_enabled = Column(Boolean, default=False, nullable=False, server_default="false")
    yt_clip_publish_mode = Column(Enum(PublishMode), default=PublishMode.manual_review, nullable=False, server_default="manual_review")
    yt_clip_daily_count = Column(Integer, default=2, nullable=False, server_default="2")
    yt_clip_min_s = Column(Integer, default=60, nullable=False, server_default="60")
    yt_clip_max_s = Column(Integer, default=120, nullable=False, server_default="120")
    yt_clip_per_video = Column(Integer, default=3, nullable=False, server_default="3")
    yt_clip_min_score = Column(Integer, default=6, nullable=False, server_default="6")
    yt_clip_max_video_age_days = Column(Integer, default=7, nullable=False, server_default="7")
    yt_clip_captions = Column(Boolean, default=True, nullable=False, server_default="true")
    yt_clip_watermark = Column(Boolean, default=True, nullable=False, server_default="true")
    # Shots without a dominant face: "smart" = 9:16 crop following the action
    # (centred for a cockpit POV), "fit" = whole frame over a blurred copy.
    yt_clip_action_crop = Column(String(8), default="smart", nullable=False, server_default="smart")
    yt_clip_title_max_chars = Column(Integer, default=60, nullable=False, server_default="60")
    yt_clip_description_max_chars = Column(Integer, default=180, nullable=False, server_default="180")
    yt_clip_enhance = Column(JSON, nullable=True)

    # ── Mode 8: AI video ──────────────────────────
    ai_video_enabled = Column(Boolean, default=False, nullable=False, server_default="false")
    ai_video_publish_mode = Column(Enum(PublishMode), default=PublishMode.manual_review, nullable=False, server_default="manual_review")
    ai_video_daily_count = Column(Integer, default=1, nullable=False, server_default="1")
    ai_video_min_score = Column(Integer, default=70, nullable=True, server_default="70")
    ai_video_template = Column(String(64), nullable=True)
    ai_video_templates = Column(JSON, nullable=True)
    ai_video_clips = Column(Integer, default=2, nullable=False, server_default="2")
    ai_video_clips_min = Column(Integer, nullable=True)
    # Video length range in seconds (None = use ai_video_clips / ai_video_clips_min).
    ai_video_seconds_min = Column(Integer, nullable=True)
    ai_video_seconds_max = Column(Integer, nullable=True)
    # Credit caps (None = no limit). A job that needs more is shortened, or waits for the next day.
    ai_video_max_credits_per_video = Column(Integer, nullable=True)
    ai_video_max_credits_per_day = Column(Integer, nullable=True)
    ai_video_narrator = Column(String(32), nullable=True)
    ai_video_narration = Column(JSON, nullable=True)  # {template_key: {"engine": "flow"|"tts", "voice": str|None}}
    ai_video_title_max_chars = Column(Integer, default=100, nullable=False, server_default="100")
    ai_video_description_max_chars = Column(Integer, default=600, nullable=False, server_default="600")
    # ── Mode 8 overlay (logo + captions) ──────────────────────────────────────
    ai_video_logo_enabled = Column(Boolean, default=True, nullable=False, server_default="true")
    ai_video_logo_size_pct = Column(Integer, default=14, nullable=False, server_default="14")
    ai_video_logo_position = Column(String(16), default="top_right", nullable=False, server_default="top_right")
    ai_video_logo_margin_pct = Column(Integer, default=3, nullable=False, server_default="3")
    ai_video_captions_enabled = Column(Boolean, default=True, nullable=False, server_default="true")
    ai_video_caption_size = Column(Integer, default=76, nullable=False, server_default="76")
    ai_video_caption_bottom_pct = Column(Integer, default=29, nullable=False, server_default="29")
    ai_video_caption_highlight = Column(String(7), default="#FFE500", nullable=False, server_default="#FFE500")
    ai_video_cover_enabled = Column(Boolean, default=True, nullable=False, server_default="true")
    # ── Viral Radar ───────────────────────────────────────────────────────────
    radar_enabled = Column(Boolean, default=False, nullable=False, server_default="false")
    radar_niches = Column(ARRAY(String), server_default="{}", nullable=False)
    radar_shadow = Column(Boolean, default=True, nullable=False, server_default="true")
    radar_min_likes = Column(Integer, default=1000, nullable=False, server_default="1000")
    radar_confirm_ratio = Column(Float, default=1.5, nullable=False, server_default="1.5")
    radar_fast_ratio = Column(Float, default=2.0, nullable=False, server_default="2.0")
    radar_fast_window_min = Column(Integer, default=60, nullable=False, server_default="60")
    radar_shelf_news_h = Column(Integer, default=72, nullable=False, server_default="72")
    radar_shelf_evergreen_h = Column(Integer, default=168, nullable=False, server_default="168")
    radar_burst_enabled = Column(Boolean, default=True, nullable=False, server_default="true")
    radar_daily_max = Column(Integer, default=3, nullable=False, server_default="3")
    visual_engine = Column(String(16), default="off", nullable=False, server_default="off")
    news_visual_engine = Column(String(16), default="off", nullable=False, server_default="off")
    fb_visual_engine = Column(String(16), default="off", nullable=False, server_default="off")
    quote_shorten_enabled = Column(Boolean, default=False, nullable=False, server_default="false")
    qa_news_enabled = Column(Boolean, default=True, nullable=False, server_default="true")
    qa_ig_enabled = Column(Boolean, default=True, nullable=False, server_default="true")
    qa_facebook_enabled = Column(Boolean, default=True, nullable=False, server_default="true")
    qa_ai_video_enabled = Column(Boolean, default=True, nullable=False, server_default="true")
    ai_video_prompt_polish_enabled = Column(Boolean, default=False, nullable=False, server_default="false")
    ai_video_clip_qc_enabled = Column(Boolean, default=False, nullable=False, server_default="false")
    ai_video_clip_qc_max_attempts = Column(Integer, default=4, nullable=False, server_default="4")

    # ── Caption criteria ──────────────────────────
    caption_tone = Column(String(64), default="engaging", nullable=False)
    caption_language = Column(String(8), default="en", nullable=False)
    caption_max_length = Column(Integer, default=500, nullable=False)
    caption_hashtag_count = Column(Integer, default=5, nullable=False)
    caption_must_include = Column(ARRAY(String), server_default="{}", nullable=False)
    caption_must_avoid = Column(ARRAY(String), server_default="{}", nullable=False)
    caption_cta_text = Column(String(256), default="", nullable=False)
    use_attribution = Column(Boolean, default=True, nullable=False)
    caption_attribution_template = Column(String(128), default="via @{source_username}", nullable=False)
    attribution_position = Column(Enum(AttributionPosition), default=AttributionPosition.caption_end, nullable=False)
    caption_custom_prompt = Column(Text, default="", nullable=False)

    # ── Image watermark (per fanpage) ─────────────
    watermark_text = Column(String(128), nullable=True)
    watermark_image_url = Column(String(512), nullable=True)  # logo watermark (overrides text on designs)
    card_logo_side = Column(String(5), nullable=True)         # image cards: "left" / "right"; NULL = left
    card_logo_width_pct = Column(Integer, nullable=True)      # share of the card width; NULL = 20

    last_synced_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)

    # ── Relationships ─────────────────────────────
    source_links = relationship("FanpageSource", back_populates="fanpage", cascade="all, delete-orphan")
    news_source_links = relationship("FanpageNewsSource", back_populates="fanpage", cascade="all, delete-orphan")
    discussion_topics = relationship("DiscussionTopic", back_populates="fanpage", cascade="all, delete-orphan")
    pinterest_sources = relationship("PinterestSource", back_populates="fanpage", cascade="all, delete-orphan")
    pinterest_content_ideas = relationship("PinterestContentIdea", back_populates="fanpage", cascade="all, delete-orphan")
    discussion_content_ideas = relationship("DiscussionContentIdea", back_populates="fanpage", cascade="all, delete-orphan")
    facebook_photo_sources = relationship("FacebookPhotoSource", back_populates="fanpage", cascade="all, delete-orphan")
    facebook_photo_ideas = relationship("FacebookPhotoIdea", back_populates="fanpage", cascade="all, delete-orphan")
    yt_clip_sources = relationship("YtClipSource", back_populates="fanpage", cascade="all, delete-orphan")
    yt_videos = relationship("YtVideo", back_populates="fanpage", cascade="all, delete-orphan")
    yt_clip_ideas = relationship("YtClipIdea", back_populates="fanpage", cascade="all, delete-orphan")
    publish_jobs = relationship("PublishJob", back_populates="fanpage")
    social_destinations = relationship("SocialDestination", back_populates="content_project", cascade="all, delete-orphan")
