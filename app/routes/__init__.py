from .auth import auth_bp
from .config_routes import config_bp
from .dashboard import dashboard_bp
from .my_dashboard import my_dashboard_bp
from .mkv_routes import mkv_bp
from .snapshot_routes import snapshot_bp
from .playlist_routes import playlist_bp
from .tools_routes import tools_bp

__all__ = [
    "auth_bp", "config_bp", "dashboard_bp", "my_dashboard_bp",
    "mkv_bp", "snapshot_bp", "playlist_bp", "tools_bp",
]
