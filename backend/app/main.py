from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.utils.logger import setup_logging
from app.api import fb_groups, group_share, group_share_pic, ai_video_engines
# Registers the after_flush listener that marks lane jobs as Group Share jobs.
import app.services.fb_share.lanes  # noqa: F401
from app.api import auth, fanpages, publish_jobs, settings as settings_router, jobs, ig_sources, dashboard, notifications, logs, news_sources, gallery, templates, yt_clips, scraper_health, analytics, strategy, hermes, ai_video_ideas, gflow_worker, ai_video_jobs, radar, f1_drivers, labeler, media_thumb, research, content_projects, social_media, social_brands, prompt_polish, media_library, image_formats, users


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    yield


app = FastAPI(
    title="IG → FB Auto Reposter",
    description="Multi-fanpage auto reposter from Instagram to Facebook via Repliz",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router)
app.include_router(fanpages.router)
app.include_router(publish_jobs.router)
app.include_router(settings_router.router)
app.include_router(jobs.router)
app.include_router(ig_sources.router)
app.include_router(dashboard.router)
app.include_router(scraper_health.router)
app.include_router(radar.router)
app.include_router(f1_drivers.router, prefix="/f1-drivers", tags=["f1-drivers"])
app.include_router(notifications.router)
app.include_router(logs.router)
app.include_router(news_sources.router)
app.include_router(gallery.router)
app.include_router(templates.router)
app.include_router(yt_clips.router)
app.include_router(analytics.router)
app.include_router(strategy.router)
app.include_router(hermes.router)
app.include_router(ai_video_ideas.router)
app.include_router(gflow_worker.router)
app.include_router(ai_video_jobs.router)
app.include_router(labeler.router)
app.include_router(research.router)
app.include_router(media_thumb.router)
app.include_router(content_projects.router)
app.include_router(social_media.router)
app.include_router(social_brands.router)
app.include_router(fb_groups.router)
app.include_router(group_share.router)
app.include_router(ai_video_engines.router)
app.include_router(group_share_pic.router)
app.include_router(prompt_polish.router)
app.include_router(media_library.router)
app.include_router(image_formats.router)
app.include_router(users.router)


@app.get("/health")
def health():
    return {"status": "ok"}
