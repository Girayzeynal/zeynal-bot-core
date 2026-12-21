# Europe source audit Retry-After verification

This marker triggers a bounded anonymous EuroLeague/EuroCup source audit that honors the shared host Retry-After cooldown. It does not change production data or forecasts.

The workflow grants an eight-minute job budget for the 360-second probe deadline plus setup and artifact-upload overhead. The audit artifact upload runs with `if: always()` so partial output is retained when the probe fails or is cancelled.
