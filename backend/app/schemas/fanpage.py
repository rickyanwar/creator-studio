from datetime import datetime
from typing import Optional, Literal
from pydantic import BaseModel, Field, field_validator, model_validator, computed_field
import zoneinfo
import re
from app.models.target_fanpages import PublishMode, AttributionPosition
from app.schemas.yt_clip_enhance import YtClipEnhance
from app.services.ig_mode import ig_mode, IGMode


class FanpageBase(BaseModel):
    caption_tone: str = "engaging"
    caption_language: str = "en"
    caption_max_length: int = 500
    caption_hashtag_count: int = 5
    caption_must_include: list[str] = []
    caption_must_avoid: list[str] = []
    caption_cta_text: str = ""
    use_attribution: bool = True
    caption_attribution_template: str = "via @{source_username}"
    attribution_position: AttributionPosition = AttributionPosition.caption_end
    caption_custom_prompt: str = ""
    watermark_text: Optional[str] = None
    watermark_image_url: Optional[str] = None
    card_logo_side: Optional[str] = Field(None, pattern=r"^(left|right)$")
    card_logo_width_pct: Optional[int] = Field(None, ge=8, le=30)
    publish_mode: PublishMode = PublishMode.manual_review
    is_active: bool = False

    # ── Locale ──
    timezone: str = "Europe/London"
    target_country: Optional[str] = None

    # ── Publish pacing (anti-bot-detection) ──
    publish_sleep_start_hour: Optional[int] = 0
    publish_sleep_end_hour: Optional[int] = 6
    publish_daily_limit: int = 45  # same default as the model and the publisher
    publish_hour_weights: Optional[dict[str, float]] = None

    # ── Content modes (Feature 2) ──
    mode1_ig_repost_enabled: bool = True
    mode2_news_content_enabled: bool = False
    mode2_publish_mode: PublishMode = PublishMode.manual_review
    mode2_gallery_keywords: list[str] = []  # deprecated — superseded by mode2_gallery_niches
    mode2_gallery_niches: list[str] = []
    mode2_default_template_id: Optional[int] = None  # deprecated — superseded by default_news_template_id
    default_quote_template_id: Optional[int] = None
    default_news_template_id: Optional[int] = None
    accent_color: Optional[str] = Field(None, pattern=r"^#[0-9A-Fa-f]{6}$")
    template_style: Optional[str] = Field(None, pattern=r"^(gp|highlight|classic)$")
    image_format_key: Optional[str] = None
    brand_override: bool = False
    accent_secondary_color: Optional[str] = Field(None, pattern=r"^#[0-9A-Fa-f]{6}$")
    badge_color: Optional[str] = Field(None, pattern=r"^#[0-9A-Fa-f]{6}$")
    badge_text_color: Optional[str] = Field(None, pattern=r"^#[0-9A-Fa-f]{6}$")
    quote_mark_color: Optional[str] = Field(None, pattern=r"^#[0-9A-Fa-f]{6}$")
    quote_streak: Optional[bool] = None

    # ── Mode 2 caption criteria (separate from Mode 1) ──
    mode2_caption_tone: str = "informative"
    mode2_caption_language: str = "en"
    mode2_caption_max_length: int = 500
    mode2_caption_hashtag_count: int = 5
    mode2_caption_cta_text: str = ""
    mode2_caption_custom_prompt: str = ""
    mode2_title_max_chars: int = 80
    # Small pill badge above the headline (e.g. "F1 NEWS") — see
    # design_renderer.render_design. None/empty falls back to
    # "{mode2_gallery_niches[0]} NEWS" at render time.
    mode2_badge_text: Optional[str] = None
    badge_breaking_enabled: bool = True
    badge_discussion_enabled: bool = True
    news_badge_percent: int = Field(100, ge=0, le=100)
    mode2_source_attribution: bool = True
    mode2_editorial_gate_enabled: bool = False

    # ── Mode 3: IG content recreate ──
    ig_recreate_enabled: bool = False
    ig_recreate_quote_template_id: Optional[int] = None
    ig_recreate_news_template_id: Optional[int] = None
    ig_recreate_smart_layout: bool = False
    ig_recreate_split_template_id: Optional[int] = None
    design_expand: bool = False

    # ── Mode 4: Discussion / hot-take content ──
    discussion_enabled: bool = False
    discussion_publish_mode: PublishMode = PublishMode.manual_review
    discussion_daily_count: int = 2
    discussion_topic_mode: str = "both"  # "news" | "evergreen" | "both"
    discussion_label_mode: str = "both"  # "discussion" | "hot_take" | "both"
    default_discussion_template_id: Optional[int] = None

    # ── Mode 5: Pinterest content ──
    pinterest_enabled: bool = False
    pinterest_publish_mode: PublishMode = PublishMode.manual_review
    pinterest_daily_count: int = 2
    pinterest_source_mode: str = "both"  # "curated" | "ai_keyword" | "both"
    pinterest_custom_prompt: str = ""
    pinterest_hashtag_count: int = 5
    pinterest_allow_low_quality: bool = False
    pinterest_post_direct: bool = False
    pinterest_ai_restore: bool = False
    pinterest_long_article: bool = False
    pinterest_chatgpt_identify: bool = False

    # ── Mode 6: Facebook photo recreate ──
    facebook_photo_enabled: bool = False
    facebook_photo_publish_mode: PublishMode = PublishMode.manual_review
    facebook_photo_daily_count: int = 2
    facebook_photo_topic_filter: Optional[str] = Field(None, max_length=300)

    # ── Mode 7: YouTube clips ──
    yt_clip_enabled: bool = False
    yt_clip_publish_mode: PublishMode = PublishMode.manual_review
    yt_clip_daily_count: int = Field(2, ge=0, le=20)
    yt_clip_min_s: int = Field(60, ge=15, le=600)
    yt_clip_max_s: int = Field(120, ge=25, le=600)
    yt_clip_per_video: int = Field(3, ge=1, le=10)
    yt_clip_min_score: int = Field(6, ge=0, le=10)
    yt_clip_max_video_age_days: int = Field(7, ge=1, le=365)
    yt_clip_captions: bool = True
    yt_clip_watermark: bool = True
    yt_clip_action_crop: str = Field("smart", pattern="^(smart|fit)$")
    yt_clip_title_max_chars: int = Field(60, ge=20, le=5000)
    yt_clip_description_max_chars: int = Field(180, ge=20, le=5000)
    yt_clip_enhance: Optional[YtClipEnhance] = None

    # ── Mode 8: AI video ──
    ai_video_enabled: bool = False
    ai_video_publish_mode: PublishMode = PublishMode.manual_review
    ai_video_daily_count: int = Field(1, ge=0, le=10)
    ai_video_min_score: Optional[int] = Field(70, ge=0, le=100)
    ai_video_template: Optional[str] = None
    ai_video_templates: Optional[list[str]] = None
    ai_video_clips: int = Field(2, ge=1, le=6)
    ai_video_clips_min: Optional[int] = Field(None, ge=1, le=6)
    ai_video_seconds_min: Optional[int] = Field(None, ge=4, le=36000)
    ai_video_seconds_max: Optional[int] = Field(None, ge=4, le=36000)
    ai_video_max_credits_per_video: Optional[int] = Field(None, ge=0, le=1000000)
    ai_video_max_credits_per_day: Optional[int] = Field(None, ge=0, le=1000000)
    ai_video_narrator: Optional[str] = None
    ai_video_narration: dict[str, dict] | None = None
    ai_video_title_max_chars: int = Field(100, ge=20, le=5000)
    ai_video_description_max_chars: int = Field(600, ge=20, le=5000)
    # ── Mode 8 overlay (logo + captions) ──
    ai_video_logo_enabled: bool = True
    ai_video_logo_size_pct: int = Field(14, ge=5, le=30)
    ai_video_logo_position: str = Field("top_right", pattern=r"^(top_right|top_left|bottom_right|bottom_left)$")
    ai_video_logo_margin_pct: int = Field(3, ge=0, le=10)
    ai_video_captions_enabled: bool = True
    ai_video_caption_size: int = Field(76, ge=40, le=140)
    ai_video_caption_bottom_pct: int = Field(29, ge=5, le=70)
    ai_video_caption_highlight: str = Field("#FFE500", pattern=r"^#[0-9A-Fa-f]{6}$")
    ai_video_cover_enabled: bool = True

    @field_validator("ai_video_cover_enabled", mode="before")
    @classmethod
    def clean_ai_video_cover_enabled(cls, v):
        return True if v is None else v

    @field_validator("ai_video_template")
    def validate_ai_video_template(cls, value):
        if value is not None:
            from app.services.video_templates import get_template

            get_template(value)
        return value

    @field_validator("ai_video_templates")
    def validate_ai_video_templates(cls, value):
        if value is not None:
            from app.services.video_templates import list_templates
            valid_keys = {t.key for t in list_templates()}
            for key in value:
                if key not in valid_keys:
                    raise ValueError(f"unknown template key: {key}")
            return list(dict.fromkeys(value))
        return value

    @model_validator(mode="after")
    def sync_ai_video_template(self):
        if self.ai_video_templates is not None:
            if len(self.ai_video_templates) > 0:
                self.ai_video_template = self.ai_video_templates[0]
            else:
                self.ai_video_template = None
        return self

    @model_validator(mode="after")
    def validate_ai_video_clips_range(self):
        if self.ai_video_clips_min is not None and self.ai_video_clips_min > self.ai_video_clips:
            raise ValueError("ai_video_clips_min must be <= ai_video_clips")
        if (
            self.ai_video_seconds_min is not None
            and self.ai_video_seconds_max is not None
            and self.ai_video_seconds_min > self.ai_video_seconds_max
        ):
            raise ValueError("ai_video_seconds_min must be <= ai_video_seconds_max")
        return self

    @field_validator("ai_video_narrator")
    @classmethod
    def validate_ai_video_narrator(cls, value):
        if value is not None:
            from app.services.video_templates import get_template, narrator_presets

            if value not in narrator_presets(get_template("motorsport_tech_explainer")):
                raise ValueError(f"unknown ai_video_narrator {value}")
        return value
    @field_validator("ai_video_narration", mode="before")
    @classmethod
    def validate_ai_video_narration(cls, value):
        if value is None:
            return value
        from app.services.tts_voices import TTS_VOICES, tts_allowed
        from app.services.video_templates import list_templates

        if not isinstance(value, dict):
            raise ValueError("ai_video_narration must be a dict")
        templates = {t.key: t for t in list_templates()}
        normalized = {}
        for key, choice in value.items():
            if key not in templates:
                raise ValueError(f"unknown template key: {key}")
            if not isinstance(choice, dict):
                raise ValueError(f"narration choice for {key} must be a dict")
            engine = choice.get("engine")
            if engine not in ("flow", "tts", "asmr"):
                raise ValueError(f"narration engine must be flow, tts or asmr for {key}")
            voice = None if engine == "asmr" else choice.get("voice")
            if voice is not None and (not isinstance(voice, str) or voice not in TTS_VOICES):
                raise ValueError(f"unknown TTS voice: {voice}")
            if engine in ("tts", "asmr") and not tts_allowed(templates[key]):
                raise ValueError(f"TTS and ASMR narration require a template supporting at least 2 clips: {key}")
            normalized[key] = {"engine": engine, "voice": voice or None}
            bed = choice.get("bed")
            if bed not in (None, "music", "asmr"):
                raise ValueError(f"narration bed must be music or asmr for {key}")
            if engine == "tts" and bed == "asmr":
                normalized[key]["bed"] = "asmr"
        return normalized

    # ── Viral Radar ───────────────────────────────────────────────────────────
    radar_enabled: bool = False
    radar_niches: list[str] = []
    radar_shadow: bool = True
    radar_min_likes: int = Field(1000, ge=1, le=10_000_000)
    radar_confirm_ratio: float = Field(1.5, ge=1.0, le=20.0)
    radar_fast_ratio: float = Field(2.0, ge=1.0, le=20.0)
    radar_fast_window_min: int = Field(60, ge=5, le=240)
    radar_shelf_news_h: int = Field(72, ge=1, le=720)
    radar_shelf_evergreen_h: int = Field(168, ge=1, le=720)
    radar_burst_enabled: bool = True
    radar_daily_max: int = Field(3, ge=0, le=100)
    visual_engine: str = Field("off", pattern="^(off|gflow|chatgpt|auto)$")
    news_visual_engine: str = Field("off", pattern="^(off|chatgpt)$")
    fb_visual_engine: str = Field("off", pattern="^(off|chatgpt)$")
    quote_shorten_enabled: bool = False
    qa_news_enabled: bool = True
    qa_ig_enabled: bool = True
    qa_facebook_enabled: bool = True
    qa_ai_video_enabled: bool = True
    ai_video_prompt_polish_enabled: bool = False
    ai_video_clip_qc_enabled: bool = False
    ai_video_clip_qc_max_attempts: int = Field(4, ge=1, le=10)

    @field_validator(
        "qa_news_enabled",
        "qa_ig_enabled",
        "qa_facebook_enabled",
        "qa_ai_video_enabled",
        mode="before",
    )
    @classmethod
    def clean_qa_toggles(cls, v):
        return True if v is None else v

    @field_validator("ai_video_prompt_polish_enabled", mode="before")
    @classmethod
    def clean_prompt_polish_toggle(cls, v):
        return False if v is None else v

    @field_validator("ai_video_clip_qc_enabled", mode="before")
    @classmethod
    def clean_clip_qc_toggle(cls, v):
        return False if v is None else v

    @field_validator("radar_niches", mode="before")
    @classmethod
    def clean_radar_niches(cls, v):
        if not isinstance(v, list):
            return v
        cleaned = []
        for x in v:
            x_str = str(x).strip()
            if x_str and len(x_str) <= 64 and x_str not in cleaned:
                cleaned.append(x_str)
        return cleaned


class FanpageUpdate(FanpageBase):
    ai_video_clip_qc_enabled: Optional[bool] = None
    brand_override: Optional[bool] = None
    ig_mode: Optional[Literal["repost", "recreate_template", "recreate_chatgpt"]] = None
    badge_breaking_enabled: Optional[bool] = None
    badge_discussion_enabled: Optional[bool] = None
    news_badge_percent: Optional[int] = Field(None, ge=0, le=100)

    @field_validator("timezone", mode="before")
    def validate_timezone(cls, v):
        if v not in zoneinfo.available_timezones():
            raise ValueError(f"Unknown IANA timezone: {v}")
        return v

    @field_validator("target_country", mode="before")
    def validate_target_country(cls, v):
        if v is None or v == "":
            return None
        if not isinstance(v, str):
            raise ValueError("target_country must be a 2-letter ISO code")
        v = v.strip().upper()
        if not re.match(r"^[A-Z]{2}$", v):
            raise ValueError("target_country must be a 2-letter ISO code")
        return v

    @field_validator("image_format_key", mode="before")
    @classmethod
    def validate_image_format_key(cls, v):
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("image_format_key must be a string")
        v = v.strip()
        if not v:
            return None
        from app.services.local_layout.formats import is_known_format

        if not is_known_format(v):
            raise ValueError(f"Unknown image format: {v}")
        return v


class FanpageSourceAdd(BaseModel):
    ig_username: str


class FanpageSourceRemove(BaseModel):
    ig_source_id: int


def _reject_bool_minimum_likes(v):
    if isinstance(v, bool):
        raise ValueError("minimum_likes must be an integer")
    return v


class FanpageSourceRecreateUpdate(BaseModel):
    ig_recreate_enabled: Optional[bool] = None  # null = inherit the fanpage's setting
    visual_engine_override: Optional[str] = None
    format: Optional[str] = None
    chatgpt_edit_prompt: str | None = None
    minimum_likes: int | None = Field(default=None, ge=1, le=10_000_000)

    @field_validator("minimum_likes", mode="before")
    @classmethod
    def validate_minimum_likes(cls, v):
        return _reject_bool_minimum_likes(v)

    @field_validator("chatgpt_edit_prompt")
    @classmethod
    def validate_chatgpt_edit_prompt(cls, v):
        if v is None:
            return None
        v = v.strip()
        if len(v) > 2000:
            raise ValueError("ChatGPT edit prompt must be at most 2000 characters")
        return v or None

    @field_validator("format")
    @classmethod
    def validate_format(cls, v):
        if v is not None:
            from app.services.ig_mode import source_from_format
            source_from_format(v)
        return v


class FanpageSourceTriggerUpdate(BaseModel):
    trigger: str = Field(..., pattern="^(every_post|viral_only)$")


class FanpageOut(FanpageBase):
    id: int
    repliz_account_id: Optional[str] = None
    name: str
    username: Optional[str] = None
    picture_url: Optional[str] = None
    platform_type: str
    is_connected: bool
    last_synced_at: Optional[datetime] = None
    created_at: datetime

    @field_validator("brand_override", mode="before")
    @classmethod
    def clean_brand_override(cls, v):
        return False if v is None else v

    @field_validator("badge_breaking_enabled", "badge_discussion_enabled", mode="before")
    @classmethod
    def clean_badge_enabled(cls, v):
        return True if v is None else v

    @field_validator("news_badge_percent", mode="before")
    @classmethod
    def clean_news_badge_percent(cls, v):
        return 100 if v is None else v

    @computed_field
    @property
    def ig_mode(self) -> str:
        return ig_mode(self)

    model_config = {"from_attributes": True}


class IGSourceRef(BaseModel):
    id: int
    ig_username: str
    album_image_indices: list[int] = [1]
    # Per-(fanpage, source) override of Mode-3 ig_recreate: null inherits the
    # fanpage's blanket ig_recreate_enabled setting.
    ig_recreate_enabled: Optional[bool] = None
    visual_engine_override: Optional[str] = None
    format: str = "follow"
    chatgpt_edit_prompt: str | None = None
    minimum_likes: int | None = None
    trigger: str = "every_post"
    # Per-source caption criteria (global; managed from the fanpage page)
    caption_tone: Optional[str] = None
    caption_language: Optional[str] = None
    caption_max_length: Optional[int] = None
    caption_hashtag_count: Optional[int] = None
    caption_cta_text: Optional[str] = None
    caption_custom_prompt: Optional[str] = None


class NewsSourceRef(BaseModel):
    id: int
    name: str
    category_url: str


class DiscussionTopicRef(BaseModel):
    id: int
    seed_text: str
    subject_hint: Optional[str] = None
    is_active: bool = True
    times_used: int = 0
    last_used_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class DiscussionTopicAdd(BaseModel):
    seed_text: str
    subject_hint: Optional[str] = None


class DiscussionTopicUpdate(BaseModel):
    seed_text: Optional[str] = None
    subject_hint: Optional[str] = None
    is_active: Optional[bool] = None


class PinterestSourceRef(BaseModel):
    id: int
    source_url: str
    label: Optional[str] = None
    is_active: bool = True
    times_used: int = 0
    last_used_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class PinterestSourceAdd(BaseModel):
    source_url: str
    label: Optional[str] = None


class PinterestSourceUpdate(BaseModel):
    source_url: Optional[str] = None
    label: Optional[str] = None
    is_active: Optional[bool] = None


class PinterestContentIdeaRef(BaseModel):
    id: int
    gallery_image_id: int
    title: str
    description: str
    source_type: str
    status: str
    created_at: datetime
    used_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class PinterestContentIdeaUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None


class DiscussionContentIdeaRef(BaseModel):
    id: int
    label: str
    question: str
    subject_name: str
    caption: str
    source_type: str
    status: str
    created_at: datetime
    used_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class DiscussionContentIdeaUpdate(BaseModel):
    label: Optional[str] = None
    question: Optional[str] = None
    subject_name: Optional[str] = None
    caption: Optional[str] = None


class DiscussionContentIdeaCreate(BaseModel):
    seed_text: str
    subject_hint: Optional[str] = None
    label: Optional[str] = None  # "DISCUSSION" | "HOT TAKE" — override, else AI picks per discussion_label_mode


class FacebookPhotoSourceRef(BaseModel):
    id: int
    page_url: str
    label: Optional[str] = None
    is_active: bool = True
    times_used: int = 0
    last_used_at: Optional[datetime] = None
    format: str = "follow"
    chatgpt_edit_prompt: str | None = None
    minimum_likes: int | None = None
    last_fetched_at: datetime | None = None

    @field_validator("format", mode="before")
    @classmethod
    def resolve_format(cls, v):
        from app.services.fb_source_format import FB_FORMATS
        return v if v in FB_FORMATS else "follow"

    model_config = {"from_attributes": True}


class FacebookPhotoSourceAdd(BaseModel):
    page_url: str
    label: Optional[str] = None
    format: str | None = None
    minimum_likes: int | None = Field(default=None, ge=1, le=10_000_000)

    @field_validator("minimum_likes", mode="before")
    @classmethod
    def validate_minimum_likes(cls, v):
        return _reject_bool_minimum_likes(v)

    @field_validator("format")
    @classmethod
    def validate_format(cls, v):
        from app.services.fb_source_format import normalize_format
        normalize_format(v)
        return v


class FacebookPhotoSourceUpdate(BaseModel):
    page_url: Optional[str] = None
    label: Optional[str] = None
    is_active: Optional[bool] = None
    format: str | None = None
    chatgpt_edit_prompt: str | None = None
    minimum_likes: int | None = Field(default=None, ge=1, le=10_000_000)

    @field_validator("minimum_likes", mode="before")
    @classmethod
    def validate_minimum_likes(cls, v):
        return _reject_bool_minimum_likes(v)

    @field_validator("format")
    @classmethod
    def validate_format(cls, v):
        from app.services.fb_source_format import normalize_format
        normalize_format(v)
        return v

    @field_validator("chatgpt_edit_prompt")
    @classmethod
    def validate_chatgpt_edit_prompt(cls, v):
        if v is None:
            return None
        v = v.strip()
        if len(v) > 2000:
            raise ValueError("ChatGPT edit prompt must be at most 2000 characters")
        return v or None


class FacebookPhotoIdeaRef(BaseModel):
    id: int
    gallery_image_id: int
    category: str
    design_title: str
    design_subtitle: Optional[str] = None
    design_caption: Optional[str] = None
    source_post_url: Optional[str] = None
    source_likes: Optional[int] = None
    source_comments: Optional[int] = None
    source_reactions: Optional[int] = None
    status: str
    created_at: datetime
    used_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class FacebookPhotoIdeaUpdate(BaseModel):
    design_title: Optional[str] = None
    design_subtitle: Optional[str] = None
    design_caption: Optional[str] = None


class YtClipSourceRef(BaseModel):
    id: int
    url: str
    kind: str
    channel_id: Optional[str] = None
    playlist_id: Optional[str] = None
    video_id: Optional[str] = None
    label: Optional[str] = None
    direction: Optional[str] = None
    is_active: bool = True
    last_checked_at: Optional[datetime] = None
    last_error: Optional[str] = None
    videos_found: int = 0

    model_config = {"from_attributes": True}


class YtClipSourceAdd(BaseModel):
    url: str = Field(min_length=1, max_length=500)
    label: Optional[str] = Field(None, max_length=256)
    direction: Optional[str] = Field(None, max_length=500)


class YtClipSourceUpdate(BaseModel):
    label: Optional[str] = Field(None, max_length=256)
    direction: Optional[str] = Field(None, max_length=500)
    is_active: Optional[bool] = None


class YtClipIdeaRef(BaseModel):
    id: int
    yt_video_row_id: int
    video_id: str
    start_s: float
    end_s: float
    title: str
    description: Optional[str] = None
    hook_text: Optional[str] = None
    virality_score: int
    transcript_excerpt: Optional[str] = None
    status: str
    preview_url: str
    video_title: Optional[str] = None
    created_at: datetime
    used_at: Optional[datetime] = None


class YtClipIdeaUpdate(BaseModel):
    title: Optional[str] = Field(None, min_length=1, max_length=200)
    hook_text: Optional[str] = Field(None, max_length=300)


class YtVideoRef(BaseModel):
    id: int
    video_id: str
    title: Optional[str] = None
    channel_name: Optional[str] = None
    published_at: Optional[datetime] = None
    duration_s: Optional[int] = None
    status: str
    skip_reason: Optional[str] = None
    last_error: Optional[str] = None
    ideas_created: int = 0
    created_at: datetime

    model_config = {"from_attributes": True}


class FanpageDetailOut(FanpageOut):
    ig_sources: list[IGSourceRef] = []
    ig_source_usernames: list[str] = []  # kept for backward compat
    news_sources: list[NewsSourceRef] = []
    discussion_topics: list[DiscussionTopicRef] = []
    discussion_content_ideas: list[DiscussionContentIdeaRef] = []
    pinterest_sources: list[PinterestSourceRef] = []
    pinterest_content_ideas: list[PinterestContentIdeaRef] = []
    facebook_photo_sources: list[FacebookPhotoSourceRef] = []
    facebook_photo_ideas: list[FacebookPhotoIdeaRef] = []
    yt_clip_sources: list[YtClipSourceRef] = []


class FanpageNewsSourceAdd(BaseModel):
    news_source_id: int


class PreviewNewsCopyRequest(BaseModel):
    title: str
    content: str
    source_name: Optional[str] = None
    provider: Optional[str] = None  # "gemini" | "groq" | None (auto)


class PreviewNewsCopyResponse(BaseModel):
    title: str
    caption: str
    provider_used: str


class PreviewCaptionRequest(BaseModel):
    source_username: str
    original_caption: str
    provider: Optional[str] = None  # "gemini" | "groq" | None (auto)


class PreviewCaptionResponse(BaseModel):
    caption: str
    provider_used: str
