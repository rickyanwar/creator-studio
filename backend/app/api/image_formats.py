"""Image formats API for local photo composites."""

from fastapi import APIRouter

from app.api.deps import CurrentUser
from app.services.local_layout.formats import list_formats

router = APIRouter(prefix="/image-formats", tags=["image-formats"])


@router.get("")
def get_image_formats(_: CurrentUser):
    """Return available image formats configured under assets/image_formats."""
    return [
        {
            "key": fmt.key,
            "name": fmt.name,
            "description": fmt.description,
            "sports": list(fmt.sports),
            "layouts": list(fmt.layouts),
        }
        for fmt in list_formats()
    ]
