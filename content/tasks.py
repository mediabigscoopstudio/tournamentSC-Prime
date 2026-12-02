"""Achievement awarding — same Celery retry shape as tournaments/tasks.py.

Triggered from tournaments/services.py whenever a fixture completes (per-
participant check) or a tournament completes (whole-roster check), rather
than a new signal — it just adds a `.delay()` call alongside the existing
result-notification side effects.
"""
import logging

from celery import shared_task

logger = logging.getLogger(__name__)


def _stats_for(profile):
    """Back-compat alias: the vocabulary achievement criteria are written in."""
    from .achievements import player_stat_vocabulary
    return player_stat_vocabulary(profile)


@shared_task(bind=True, max_retries=3, default_retry_delay=30)
def check_and_award_achievements_task(self, user_id):
    from accounts.models import PlayerProfile

    profile = PlayerProfile.objects.filter(user_id=user_id).first()
    if not profile:
        return
    try:
        from .achievements import award_achievements
        award_achievements(profile)
    except Exception as exc:
        logger.warning('Achievement check failed for user %s: %s', user_id, exc)
        try:
            raise self.retry(exc=exc)
        except self.MaxRetriesExceededError:
            logger.error('Giving up on achievement check for user %s', user_id)
