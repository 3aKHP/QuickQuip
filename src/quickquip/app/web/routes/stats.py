from fastapi import APIRouter

router = APIRouter()


@router.get("/stats")
def get_stats():
    from quickquip.app.message_pipeline import STATS_PATH, stats_tracker

    stats_tracker.reload_if_changed(STATS_PATH)
    return stats_tracker.to_dict()
