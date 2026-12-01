"""Interactive analytics page: BTC, ETH and NVDA candles with the sharp moves of the urgent study and their news.

    python -m analytics.build      # once, on a machine with the study data (data/research): writes data/analytics.db
    python -m analytics.update     # on the server by a systemd timer: new candles, new moves, their news
    python -m analytics.server     # on the server: the page and its JSON API behind Caddy (HTTPS), owner only

The bot does not import this package; it only builds links (tripwire.webapp). See docs/ANALYTICS.md.
"""
