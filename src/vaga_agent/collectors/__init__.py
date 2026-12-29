from .base import BaseCollector
from .github_vagas import GitHubVagasCollector
from .gmail_alerts import GmailJobAlertsCollector
from .gupy_search import GupySearchCollector
from .linkedin_posts import LinkedInPostsCollector
from .public_apis import PublicJobAPIsCollector
from .whatsapp_groups import WhatsAppGroupsCollector

__all__ = [
    "BaseCollector",
    "GitHubVagasCollector",
    "GmailJobAlertsCollector",
    "GupySearchCollector",
    "LinkedInPostsCollector",
    "PublicJobAPIsCollector",
    "WhatsAppGroupsCollector",
]
