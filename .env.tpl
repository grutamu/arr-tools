# The arr keys are the ones recyclarr already uses.
SONARR_API_KEY=op://docker/recyclarr/SONARR_API_KEY
SONARR_ANIME_API_KEY=op://docker/recyclarr/SONARR_ANIME_API_KEY
RADARR_API_KEY=op://docker/recyclarr/RADARR_API_KEY
RADARR_4K_API_KEY=op://docker/recyclarr/RADARR_4K_API_KEY

# Create this item before the first deploy -- op run fails on a missing reference.
DISCORD_WEBHOOK_URL=op://docker/arr-triage/DISCORD_WEBHOOK_URL
