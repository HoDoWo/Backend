import ai_quota
import fastapi

ai_limits_router = fastapi.APIRouter()


@ai_limits_router.get("/api/ai/limits")
async def ai_limits(request: fastapi.Request) -> dict:
    """Remaining AI requests of the caller for chat and AR, and when they reset.

    Does not consume a request: the app calls it when a screen opens to show
    the current allowance before the user sends anything.
    """
    return ai_quota.status(request)
