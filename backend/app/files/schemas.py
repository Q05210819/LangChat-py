from app.api.errors import PlatformDTO


class FileDTO(PlatformDTO):
    """Mirrors the upstream AigcOss fields consumed by the existing frontend."""

    id: str
    filename: str
    original_filename: str
    url: str
    path: str
    size: int
    ext: str
    content_type: str
    platform: str
    create_time: int
    update_time: int
