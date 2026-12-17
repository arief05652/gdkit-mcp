from collections.abc import Awaitable, Callable

ProgressCallback = Callable[[float, float | None, str | None], Awaitable[None]]


async def report_progress(
    callback: ProgressCallback | None,
    progress: float,
    total: float | None = None,
    message: str | None = None,
) -> None:
    if callback is not None:
        await callback(progress, total, message)
