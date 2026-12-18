"""
Web-API für das Collagen-Studio im Admin-Panel.
"""

import base64
import shlex
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException

from shared.api_deps import require_permission
from shared.chart_collage import (
    STREAMER_CARDS_VIEW,
    CollageError,
    CollageTile,
    build_chart_collage,
    infer_grid,
)
from shared.chart_image import ChartImageError
from shared.chart_views import is_view_alias, normalize_view
from shared.collage_sql import parse_collage_sql
from shared.config import config
from shared.database import (
    get_streamer_by_id_or_username,
    get_streamer_group,
    resolve_streamer_group,
)
from shared.permissions import PERM_ANALYTICS_VIEW
from shared.schemas import CollageRenderRequest
from shared.streamer_grid import build_streamer_grid
from shared.widget_chart import normalize_metric, normalize_period

router = APIRouter()


def _parse_layout(layout: Optional[str]) -> Tuple[Optional[int], Optional[int]]:
    raw = str(layout or "").strip().lower()
    if not raw or raw == "auto":
        return None, None
    parts = raw.replace("×", "x").replace("*", "x").split("x")
    if len(parts) != 2 or not parts[0].strip().isdigit() or not parts[1].strip().isdigit():
        raise CollageError("Layout erwartet im Format SPALTENxZEILEN, z. B. 2x2.")
    return int(parts[0].strip()), int(parts[1].strip())


def _resolve_sql_tiles(sql_text: str, max_tiles: int) -> Tuple[List[CollageTile], int, int, str, bool]:
    raw = str(sql_text or "").strip()
    if not raw:
        raise CollageError("Bitte eine SQL-Abfrage eingeben.")
    try:
        tokens = shlex.split(raw)
    except ValueError as exc:
        raise CollageError(f"Ungültige Anführungszeichen in SQL: {exc}") from exc
    if not tokens:
        raise CollageError("Bitte eine SQL-Abfrage eingeben.")
    if tokens[0].lower() not in ("select", "sql", "query"):
        tokens = ["SELECT", *tokens]

    request = parse_collage_sql(tokens, max_tiles=max_tiles)
    group_cache: Dict[str, Any] = {}
    streamer_cache: Dict[str, Any] = {}
    resolved: List[CollageTile] = []

    for tile in request.tiles:
        scope = str(tile.scope_ref or "").strip()
        streamer_id: Optional[int] = None
        streamer_name = ""
        group_id: Optional[int] = None
        group_name = ""
        lowered = scope.lower()
        if lowered.startswith(("gruppe:", "group:", "g:")):
            name = scope.split(":", 1)[1].strip()
            key = name.lower()
            if key not in group_cache:
                group_cache[key] = resolve_streamer_group(name)
            grp = group_cache[key]
            if not grp:
                raise CollageError(f"Gruppe '{name}' nicht gefunden.")
            group_id = int(grp["id"])
            group_name = str(grp.get("name") or name)
        elif scope:
            uname = scope.lstrip("@").strip()
            key = uname.lower()
            if key not in streamer_cache:
                streamer_cache[key] = get_streamer_by_id_or_username(uname)
            row = streamer_cache[key]
            if not row:
                raise CollageError(f"Streamer @{uname} nicht gefunden.")
            streamer_id = int(row["id"])
            streamer_name = str(row.get("username") or uname)

        resolved.append(
            CollageTile(
                view=tile.view,
                period=tile.period,
                metric=tile.metric,
                streamer_id=streamer_id,
                streamer_name=streamer_name,
                group_id=group_id,
                group_name=group_name,
                label=tile.label,
            )
        )
    return resolved, request.rows, request.cols, request.title, request.force_refresh


@router.post(
    "/api/collages/render",
    tags=["Analytics"],
    dependencies=[Depends(require_permission(PERM_ANALYTICS_VIEW))],
)
@router.post(
    "/api/v1/collages/render",
    tags=["Analytics"],
    dependencies=[Depends(require_permission(PERM_ANALYTICS_VIEW))],
)
def api_render_collage(payload: CollageRenderRequest):
    """Rendert eine Chart-Kollage oder ein Streamer-Grid als PNG für das Admin-Panel."""
    mode = str(payload.mode or "charts").strip().lower()
    period = normalize_period(payload.period)
    metric = normalize_metric(payload.metric)
    clean_title = str(payload.title or "").strip()[:80]
    max_tiles = int(config.telegram_collage_max_tiles or 9)

    try:
        if mode == "cards":
            image = build_streamer_grid(
                period=period,
                metric=metric,
                title=clean_title,
                force_refresh=bool(payload.force_refresh),
            )
            return {
                "image_base64": base64.b64encode(image.png).decode("ascii"),
                "width": image.width,
                "height": image.height,
                "digest": image.digest,
                "caption": image.caption,
                "cols": 0,
                "rows": 0,
                "tile_count": image.count,
            }

        if mode == "sql":
            tiles, rows, cols, sql_title, sql_refresh = _resolve_sql_tiles(
                payload.sql, max_tiles=max_tiles
            )
            if any(t.view == STREAMER_CARDS_VIEW for t in tiles):
                if len(tiles) != 1:
                    raise CollageError("CARDS muss allein in SELECT stehen.")
                card_tile = tiles[0]
                if card_tile.streamer_id or card_tile.group_id:
                    raise CollageError("CARDS unterstützt nur FROM ALL.")
                image = build_streamer_grid(
                    period=card_tile.period,
                    metric=card_tile.metric,
                    title=sql_title or clean_title,
                    force_refresh=bool(payload.force_refresh or sql_refresh),
                )
                return {
                    "image_base64": base64.b64encode(image.png).decode("ascii"),
                    "width": image.width,
                    "height": image.height,
                    "digest": image.digest,
                    "caption": image.caption,
                    "cols": 0,
                    "rows": 0,
                    "tile_count": image.count,
                }
            collage = build_chart_collage(
                tiles=tiles,
                rows=rows,
                cols=cols,
                title=sql_title or clean_title,
                force_refresh=bool(payload.force_refresh or sql_refresh),
            )
            return {
                "image_base64": base64.b64encode(collage.png).decode("ascii"),
                "width": collage.width,
                "height": collage.height,
                "digest": collage.digest,
                "caption": collage.caption,
                "cols": collage.cols,
                "rows": collage.rows,
                "tile_count": len(collage.tiles),
            }

        # Standard: mode == "charts"
        views: List[str] = []
        for raw_view in payload.views or []:
            if is_view_alias(raw_view):
                norm = normalize_view(raw_view)
                if norm not in views:
                    views.append(norm)
        if not views:
            raise CollageError("Mindestens eine Chart-Ansicht auswählen.")
        if len(views) > max_tiles:
            raise CollageError(f"Maximal {max_tiles} Kacheln pro Kollage.")

        streamer_id: Optional[int] = None
        streamer_name = ""
        group_id: Optional[int] = None
        group_name = ""
        scope_type = str(payload.scope_type or "all").strip().lower()
        if scope_type == "group" and payload.group_id:
            grp = get_streamer_group(int(payload.group_id))
            if not grp:
                raise CollageError("Ausgewählte Gruppe nicht gefunden.")
            group_id = int(grp["id"])
            group_name = str(grp.get("name") or "")
        elif scope_type == "streamer" and payload.streamer_id:
            row = get_streamer_by_id_or_username(int(payload.streamer_id))
            if not row:
                raise CollageError("Ausgewählter Streamer nicht gefunden.")
            streamer_id = int(row["id"])
            streamer_name = str(row.get("username") or "")

        tiles = [
            CollageTile(
                view=view,
                period=period,
                metric=metric,
                streamer_id=streamer_id,
                streamer_name=streamer_name,
                group_id=group_id,
                group_name=group_name,
            )
            for view in views
        ]
        layout_cols, layout_rows = _parse_layout(payload.layout)
        if not layout_cols or not layout_rows:
            layout_cols, layout_rows = infer_grid(len(tiles))
        collage = build_chart_collage(
            tiles=tiles,
            rows=layout_rows,
            cols=layout_cols,
            title=clean_title,
            force_refresh=bool(payload.force_refresh),
        )
        return {
            "image_base64": base64.b64encode(collage.png).decode("ascii"),
            "width": collage.width,
            "height": collage.height,
            "digest": collage.digest,
            "caption": collage.caption,
            "cols": collage.cols,
            "rows": collage.rows,
            "tile_count": len(collage.tiles),
        }
    except (CollageError, ChartImageError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
