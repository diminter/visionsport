"""Editorial categories for Vision Sport marketing campaigns."""

from enum import StrEnum


class CampaignCategory(StrEnum):
    GLOBAL_RECRUITMENT = "global-recruitment"
    COUNTRY_SPECIFIC_RECRUITMENT = "country-specific-recruitment"
    SPORTS_REPORTER_STORIES = "sports-reporter-stories"
    CORPORATE_ANNOUNCEMENTS = "corporate-announcements"
    BUSINESS_DEVELOPMENT = "business-development"
    LIVE_SPORTS_DATA = "live-sports-data"
    SPORTS_NEWS = "sports-news"
    SPORTS_ANALYTICS = "sports-analytics"
    MATCHDAY_COMICS = "matchday-comics"
    FULL_TIME_COMICS = "full-time-comics"
    BREAKING_NEWS_COMICS = "breaking-news-comics"
    WEEKLY_SPORTS_MEMES = "weekly-sports-memes"
    COMMUNITY_ENGAGEMENT = "community-engagement"
