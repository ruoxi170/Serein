"""Event pipeline backlog and a manual run entry."""
from fastapi import APIRouter
from ..extensions.pipeline_progress import progress_report


def routes(settings, auth):
    router = APIRouter(dependencies=auth)

    @router.get('/api/pipeline/progress')
    @router.get('/v1/pipeline/progress')
    def progress():
        return progress_report(settings.database)

    @router.post('/api/pipeline/run-now')
    @router.post('/v1/pipeline/run-now')
    async def run_now():
        from ..deployment import read_settings
        from ..extensions.pipeline import initialize, flush_routes, _advance
        if not read_settings(settings.database)['pipeline']['auto_enabled']:
            return {'status': 'auto_paused'}
        initialize(settings.database)
        await flush_routes(settings.database)
        return await _advance(settings.database, include_recent=True)

    return router
